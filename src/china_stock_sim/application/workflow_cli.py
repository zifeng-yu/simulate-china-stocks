"""Explicit workflow commands; inspection never creates a lock or calls providers."""

import sqlite3
from datetime import timedelta
from time import monotonic, sleep

from china_stock_sim.application.workflow import WorkflowApplication
from china_stock_sim.config import load_settings
from china_stock_sim.market.contracts import aware_time
from china_stock_sim.runtime.net_time import idle_wait, scope_round_finished, scope_round_started
from china_stock_sim.runtime.recording import emit_event, invocation_location
from china_stock_sim.scheduler.calendar_schedule import next_calendar_check
from china_stock_sim.scheduler.planning import evening_due_at

COMMANDS = {"workflow-inspect", "workflow-run"}


def register_commands(commands):
    commands.add_parser("workflow-inspect", help="只读查看真实日程、账户欠账与恢复状态")
    run = commands.add_parser(
        "workflow-run", help="按真实时钟显式执行整日流程与恢复，遵守各层启用配置"
    )
    run.add_argument(
        "--detailed-diagnostics",
        action="store_true",
        help="仅该次运行启用策略组装及冻结的栈位置计数，不记录调用内容",
    )
    run.add_argument("--download", action="store_true", help="允许数据层按已有来源规则补缺")
    run.add_argument(
        "--scheduled", action="store_true", help="自动触发；要求启用且不在业务避让时段"
    )


def _within_invocation(application, now, reserve_seconds=0):
    return (
        monotonic() + reserve_seconds < application.invocation_deadline
        and getattr(application, "invocation_started_at", now) <= now
        and (not hasattr(application, "invocation_ends_at")
             or now + timedelta(seconds=reserve_seconds) < application.invocation_ends_at)
    )


def _new_evening(application, result, round_started):
    """The old run has finished and released the writer. Read the exchange calendar before handing off."""
    day = result.get("session")
    target = result.get("target_session")
    if (
        result.get("state") not in {"COMPLETE", "PARTIAL"}
        or not result.get("run_id")
        or not day
        or not target
        or result.get("run_outcome") not in {"COMPLETE", "SAFE_HANDOFF", "WAITING"}
    ):
        return False
    now = application._now()
    due = evening_due_at(now.date().isoformat(), application.settings.raw["schedule"])
    if not (
        round_started < due <= now
        and day < now.date().isoformat()
        and _within_invocation(application, now)
    ):
        return False
    try:
        # A previous target's last necessary run needs its own successful process END.
        evening = application.journal.read_current().get("evenings", {}).get(target, {})
        owner = evening.get("last_necessary_run") or {}
        here = invocation_location()
        if owner.get("run_id") == result["run_id"] or (here and owner.get("invocation") == here):
            return False
        schedule = application._schedule()
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        return False
    new_day = schedule.get("completed_session")
    new_target = schedule.get("planning_target")
    if (
        schedule.get("state") != "READY"
        or not schedule.get("plan_allowed")
        or not new_day
        or not new_target
        or not (day < new_day < new_target and target < new_target)
        or not _within_invocation(application, application._now())
    ):
        return False
    emit_event(
        "workflow.target_handoff",
        event_version=1,
        session=day,
        target_session=target,
        run_id=result["run_id"],
        scheduled_for=new_day,
        reason="NEW_EVENING_DUE",
    )
    return True


def cutoff_wake(application, result, already_waited, round_started=None):
    """One unlocked retry for a real source condition maturing before the next ordinary tick."""
    target = result.get("target_session")
    if already_waited or result.get("state") != "PARTIAL" or not target:
        return False
    config = application.settings.raw["schedule"]
    now = application._now()
    cutoff = aware_time(target + "T" + config["plan_cutoff"] + ":00+08:00")
    next_tick = next_calendar_check(now, config["awake_check_minutes"])
    if (
        now >= cutoff
        or (round_started and now < round_started)
        or not _within_invocation(application, now)
    ):
        return False
    day = result.get("session")
    final_tick = cutoff <= next_tick
    if not final_tick and (not day or now < evening_due_at(day, config)):
        return False
    bound = min(cutoff, next_tick, getattr(application, "invocation_ends_at", cutoff))
    waits = []
    # Optional S4 has its own phase result and need not be present in the primary steps.
    for step in [*result.get("steps", []), result.get("strategy_four") or {}]:
        if (
            step.get("state") not in {"WAITING", "WAITING_DATA", "WAITING_INPUT", "PARTIAL"}
            or step.get("target_session", target) != target
            or (day and step.get("session", day) != day)
            or not step.get("next_retry_at")
        ):
            continue
        try:
            when = aware_time(step["next_retry_at"])
            known = {aware_time(t) for t in (step.get("source_cooldowns") or {}).values()}
        except (ValueError, TypeError, AttributeError):
            continue
        if known and when not in known:
            continue
        if not known and step.get("reason") not in {"SOURCE_COOLDOWN", "SOURCE_RATE_LIMIT"}:
            continue
        if (round_started or now) <= when < bound:
            waits.append(when)
    if not waits:
        return False
    when = min(waits)
    seconds = max(0.0, (when - now).total_seconds())
    if seconds >= application.invocation_deadline - monotonic():
        return False
    if seconds:
        emit_event(
            "workflow.cutoff_wait",
            target_session=target,
            started_at=now.isoformat(),
            next_retry_at=when.isoformat(),
            reason="SOURCE_RETRY_BEFORE_NEXT_TICK",
        )
        with idle_wait():
            sleep(seconds)
    woke = application._now()
    if not (max(now, when) <= woke < bound and _within_invocation(application, woke)):
        emit_event(
            "workflow.source_retry_deferred",
            event_version=1,
            target_session=target,
            started_at=woke.isoformat(),
            next_retry_at=when.isoformat(),
            reason="RECHECK_WINDOW_EXPIRED",
        )
        return False
    emit_event(
        "workflow.cutoff_wake",
        target_session=target,
        started_at=woke.isoformat(),
        next_retry_at=when.isoformat(),
        elapsed_ms=round((woke - now).total_seconds() * 1000),
        reason="SOURCE_RETRY_BEFORE_NEXT_TICK",
    )
    return True


def execute(args, root):
    application = WorkflowApplication(load_settings(root))
    scheduled = args.command == "workflow-run" and args.scheduled
    if not scheduled:
        clock = scope_round_started()
        result = (
            application.inspect()
            if args.command == "workflow-inspect"
            else application.run(download=args.download, scheduled=False)
        )
        scope_round_finished(clock, result)
    else:
        seconds = application.settings.raw["schedule"]["max_run_seconds"]
        application.invocation_started_at = application._now()
        application.invocation_ends_at = application.invocation_started_at + timedelta(
            seconds=seconds
        )
        application.invocation_deadline = monotonic() + seconds
        seen = set()
        waited = False
        handed_off = False
        result = None
        continuation_reserve = 0
        while True:
            round_started = application._now()
            if result is not None and not _within_invocation(
                application, round_started, continuation_reserve
            ):
                result["continue_work"] = False
                result["handoff_reason"] = "NEXT_SCHEDULED_OPPORTUNITY"
                break
            # macOS monotonic time and wall time can advance differently through sleep.
            wall_left = (application.invocation_ends_at - round_started).total_seconds()
            application.invocation_deadline = min(
                application.invocation_deadline, monotonic() + wall_left
            )
            clock = scope_round_started()
            result = application.run(download=args.download, scheduled=True)
            scope_round_finished(clock, result)
            continuation_reserve = 0
            if not handed_off and _new_evening(application, result, round_started):
                handed_off = True
                continue
            if result.get("continue_work"):
                token = result.get("continuation_token")
                continuation_reserve = result.get("archive_continuation_reserve", 0)
                if (
                    token
                    and token not in seen
                    and _within_invocation(application, application._now(), continuation_reserve)
                ):
                    seen.add(token)
                    continue
                result["continue_work"] = False
                result["handoff_reason"] = "NEXT_SCHEDULED_OPPORTUNITY"
            elif cutoff_wake(application, result, waited, round_started):
                waited = True
                continue
            break
    return result, 0 if result["state"] in {"READY", "COMPLETE", "DISABLED", "SKIPPED"} else 2
