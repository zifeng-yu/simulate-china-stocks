"""The optional S4 work after the primary daily workflow has closed."""

import sqlite3
from datetime import date, timedelta
from time import monotonic

from china_stock_sim.application.strategy_four import StrategyFourApplication
from china_stock_sim.application.workflow_ledger import safe_error
from china_stock_sim.common.fees import aware_time
from china_stock_sim.common.policies import policy_digest
from china_stock_sim.common.strategy_four_market import holding_window_start
from china_stock_sim.common.strategy_four_runtime import DECISION_RESERVE, options
from china_stock_sim.ledger.decision_evidence import verification_scope
from china_stock_sim.ledger.kernel import ledger_write_budget
from china_stock_sim.ledger.strategy_decisions import decision_identity
from china_stock_sim.ledger.strategy_four_planning import resume
from china_stock_sim.market.calendar import TradingCalendar
from china_stock_sim.market.contracts import PendingEventRange
from china_stock_sim.market.disclosure_collect import DisclosureCollector, state_value, target_limit
from china_stock_sim.market.disclosure_diagnostics import required_evidence


def _pending(reason, **details):
    return {"state": "WAITING_DATA", "reason": reason, **details}


def _success(result):
    return result.get("state") in {"APPLIED", "ALREADY_APPLIED", "COMPLETE", "READY", "UNCHANGED"}


def _budget(workflow, cutoff=None):
    seconds = workflow._remaining()
    if cutoff is not None:
        seconds = min(seconds, (cutoff - workflow._now()).total_seconds())
    return max(0, int(seconds))


def _warm_frozen(workflow, account, target, receipt):
    if receipt["state"] == "READY":
        return {"state": "FROZEN", "plan_id": receipt["plan_id"], "reason": "FROZEN_PLAN_EXISTS"}
    loc = workflow.ledger.get_plan_header(account, target_session=target)
    if not loc:
        return _pending("S4_FROZEN_PROOF_PENDING")
    workflow.execution._view(account, loc["plan_id"])
    return {"state": "FROZEN", "plan_id": loc["plan_id"]}


def refresh_frozen_receipt(workflow, account, target, receipt):
    """Rebuild disposable proofs for an existing plan and confirm the same ledger identity."""
    try:
        with verification_scope(workflow.root, persist=True):
            checked = _warm_frozen(workflow, account, target, receipt)
            if checked["state"] == "FROZEN":
                current = workflow.ledger.frozen_plan_receipt(account, target_session=target)
                if current["state"] == "READY" and current["plan_id"] == checked["plan_id"]:
                    return current
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error) as exc:
        safe_error(exc)
    return receipt


def _settle(workflow, account, day, schedule, download):
    counted = {}
    if download and workflow.settings.raw["market"]["enabled"] and _budget(workflow) >= 10:
        collection = workflow.data.collect(
            day,
            (account,),
            download=True,
            candidates=(),
            history_window=20,
            include_indices=False,
            historical=True,
            automatic=workflow.scheduled,
            budget_seconds=min(60, _budget(workflow) - 5),
            max_requests=32,
        )
        counted = {"requests_this_run": collection.get("requests_this_run", 0)}
        refreshed = workflow._refresh_inputs(account, schedule["completed_session"])
        if not _success(refreshed):
            return {**refreshed, **counted}
        revised = workflow._due(account, schedule)
        if not revised:
            return {"state": "COMPLETE", **counted}
        if revised[0] != day:
            return _pending("S4_EARLIER_SESSION_PENDING", **counted)
    settled = workflow._observe(
        "settlement", lambda: workflow._settle_day(account, day), session=day, account_id=account
    )
    return {**settled, **counted}


def _windows(workflow, account, day, target, now):
    policy = workflow.ledger.get_account_policy(account, target)["policy"]
    size = policy.get("parameters", {}).get("discovery_sessions", 3)
    if size not in (3, 5):
        raise ValueError("策略四发现期无效")
    for count in ((5, 3) if size == 5 else (3,)):
        window = workflow.market.calendar_operation("window", day, size=count, knowledge_cutoff=now.isoformat())
        if window.ready and len(window.data) == count and window.data[-1] == day:
            return size, window.data[-3], window.data[0] if count == 5 else None
    return size, None, None


def _supplement(workflow, primary, earlier, now, seconds):
    """Use the independent closed-day quota only after primary coverage is ready."""
    if not earlier:
        return {}
    end = date.fromisoformat(primary) - timedelta(days=1)
    if (end - date.fromisoformat(earlier)).days >= 10:
        return {"state": "SKIPPED", "reason": "EARLIER_WINDOW_TOO_WIDE"}
    try:
        collector = DisclosureCollector(workflow.root, clock=workflow.clock)
        gaps = []
        cursor = date.fromisoformat(earlier)
        while cursor <= end:
            token = cursor.isoformat()
            for market in ("SH", "SZ"):
                if not collector.store.current_coverage(market, token, token, now, verify=True):
                    gaps.append({"market": market, "date": token})
            cursor += timedelta(days=1)
        if not gaps:
            return {"state": "COMPLETE", "missing_windows": []}
        budget = min(45, seconds - DECISION_RESERVE - 15, _budget(workflow) - DECISION_RESERVE - 15)
        if budget < 31:
            return {"state": "PARTIAL", "missing_windows": gaps, "reason": "DECISION_RESERVE"}
        result = collector.prewarm(start=earlier, end=end.isoformat(), download=True,
            budget_seconds=budget, monotonic_deadline=min(workflow.deadline, monotonic()+budget))
        return {k: result[k] for k in ("state", "reason", "missing_windows", "round") if k in result}
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return {"state": "PARTIAL", "reason": "EARLIER_SOURCE_PENDING"}


def _collect(workflow, account, day, target, seconds, *, prepare_only=False):
    book = workflow.ledger
    needed = book.required_market_inputs(account, day)
    known = workflow._now()
    size, primary, earlier = _windows(workflow, account, day, target, known)
    if not primary:
        return {}
    snapshot = book.report_snapshot(account, target, mode="recent")
    current = resume(book, workflow.root, snapshot, target, day, known)
    holding_start, _ = holding_window_start(primary, current.get("prior_plan"))
    opened = tuple(event["code"] for event in current["entry_history"] if event["status"] == "OPEN")
    collector = DisclosureCollector(workflow.root, clock=workflow.clock)
    extra = {}
    if earlier and not prepare_only and _directory_gaps(workflow, primary, known) == []:
        began = monotonic()
        extra = _supplement(workflow, primary, earlier, known, seconds)
        seconds = max(0, int(seconds - (monotonic() - began)))
        if seconds < 31:
            return {"earlier_preflight": extra, "collection_reason": "DECISION_RESERVE"}
    result = collector.run(
        as_of=day,
        target=target,
        holdings=needed["holdings"],
        orders=needed["pending_orders"],
        actions=needed["pending_actions"],
        open_entries=opened,
        holding_since=holding_start,
        pending_ranges=tuple(PendingEventRange(**row) for row in needed["pending_event_ranges"]),
        download=True,
        download_market=not prepare_only,
        discovery_sessions=size,
        budget_seconds=seconds,
        monotonic_deadline=workflow.deadline,
    )
    progress = result.get("progress") or result
    counts = result.get("round") or {}
    issues = progress.get("issues", ())
    blocking = next((i.get("kind") for i in issues if i.get("kind") in {
        "DOCUMENT_PENDING", "DOCUMENT_FIELDS_PENDING", "PDF_PARSER_UNAVAILABLE", "MISSING_PDF_ROUTE",
        "MARKET_INPUT_NOT_COMPLETE", "RELATED_DOCUMENT_UNCONFIRMED", "COVERAGE_GAP", "MARKET_WRITER_BUSY"
    }), None)
    batches = progress.get("batches")
    remaining = max(0, 2 - batches) if type(batches) is int else None
    if progress.get("quota_contract") == "TARGET_RESOURCES":
        remaining = None
    elif result.get("reason") == "TARGET_BUDGET_EXHAUSTED":
        remaining = 0
    return {
        "collection_state": result["state"],
        "discovery_sessions": size,
        "primary_start": primary,
        "earlier_start": earlier,
        "earlier_preflight": extra,
        "collection_reason": result.get("reason"),
        "required_evidence": required_evidence(result, getattr(collector, "state", {}), target, workflow._now()),
        **({"earlier_collection": progress["earlier_collection"]} if progress.get("earlier_collection") else {}),
        "blocker": blocking,
        **{k: progress[k] for k in ("remaining_directory_requests", "remaining_seconds",
            "remaining_pdf_requests", "remaining_pdf_bytes", "remaining_market_requests", "pages",
            "progress_key", "advanced", "last_progress_at", "next_retry_at", "source_cooldowns",
            "source_status") if k in progress},
        "candidate_count": len(progress.get("deep_read_codes", ())),
        "document_count": len(progress.get("document_observation_ids", ())),
        **({"remaining_batches": remaining} if remaining is not None else {}),
        "missing_windows": progress.get("missing_windows", []),
        "missing_documents": [i["scope"] for i in progress.get("issues", ())
                              if i.get("kind") in {"DOCUMENT_PENDING", "DOCUMENT_FIELDS_PENDING",
                                                   "MISSING_PDF_ROUTE", "RELATED_DOCUMENT_UNCONFIRMED"}][:40],
        "wake_condition": result.get("reason") or "NEXT_ELIGIBLE_TICK",
        "directories_complete": progress.get("directories_complete"),
        "directories_required": progress.get("directories_required"),
        "directories_reused": result.get("directories_reused"),
        "disclosure_batches": progress.get("batches"),
        "disclosure_pdf_requests": counts.get("pdf_count", 0),
        "disclosure_bytes": counts.get("directory_received_bytes", 0)
        + counts.get("pdf_received_bytes", 0),
        "requests_this_run": (
            (extra.get("round") or {}).get("directories", 0) + counts.get("directories", 0)
            + counts.get("pdf_count", 0)
            + (result.get("reused_market_update") or {}).get("requests", 0)
            + (progress.get("earlier_collection") or {}).get("requests", 0)
        ),
    }


def _directory_gaps(workflow, start, now):
    """Check every required daily seal before trusting a completed checkpoint."""
    collector = DisclosureCollector(workflow.root, clock=workflow.clock)
    first = date.fromisoformat(start)
    days = (now.date() - first).days
    if not 0 <= days <= 14:
        return None
    result = []
    venues = [m for m in ("SH", "SZ") if not collector.store.current_coverage(
        m, start, now.date().isoformat(), now, verify=True)]
    for offset in range(days + 1):
        token = (first + timedelta(days=offset)).isoformat()
        for market in venues:
            if not collector.store.current_coverage(market, token, token, now, verify=True):
                result.append({"market": market, "date": token})
    return result


def _reusable_binding(book, account, target):
    """A stale proposal needs fresh evidence too, especially after midnight."""
    binding = book.get_strategy_decision_binding(account, decision_id=decision_identity(account, target))
    if not binding or binding["state"] == "WAITING_INPUT":
        return None
    if binding["state"] in {"PREPARED", "PROPOSED"}:
        row = book.get_strategy_decision(account, target_session=target)
        if not row or row["account_revision"] != book.revision_state(account)["account_revision"]:
            return None
    return binding


def prepare_evening(workflow, day, target, *, resume_slice=False):
    """One initial disclosure slice under the workspace lock, without ledger writes."""
    configured = options(workflow.settings)
    if not configured or not target or not workflow.settings.raw["market"]["enabled"]:
        return
    account, limit = configured
    book = workflow.ledger
    cutoff = aware_time(target + "T09:00:00+08:00")
    if workflow._now() >= cutoff or _budget(workflow, cutoff) <= DECISION_RESERVE + 10:
        return
    if (book.frozen_plan_receipt(account, target_session=target)["state"] != "ABSENT"
            or book.get_account_policy(account, target)["policy"]["strategy_id"] != "S4"):
        return
    start = book.revision_state(account)["simulation_start_session"]
    if not start or start > target:
        return
    path = workflow.root / "data/state/disclosures" / f"target-{target}.json"
    if _reusable_binding(book, account, target):
        return {"decision_ready": True}
    if path.exists():
        state = state_value(path, {})
        previous = state.get("last_result") or {}
        if state.get("as_of") == day and state.get("status") == "COMPLETE" and state.get("end") == workflow._now().date().isoformat():
            now = workflow._now()
            _, primary, earlier = _windows(workflow, account, day, target, now)
            if (primary and previous.get("start") == primary
                    and (state.get("scope") or {}).get("earlier_start") == earlier
                    and _directory_gaps(workflow, primary, now) == []):
                return {"decision_ready": True}
        if not resume_slice:
            return
        retry = previous.get("next_retry_at")
        if (state.get("as_of") != day or state.get("end") == workflow._now().date().isoformat()
                and retry and aware_time(retry) > workflow._now()):
            return
    def collect():
        allowance = limit if resume_slice else min(limit, 50)
        summary = _collect(workflow, account, day, target, min(allowance, _budget(workflow, cutoff)), prepare_only=True)
        return {"state": "WAITING_INPUT", "reason": "S4_DISCLOSURE_PREPARATION", **summary}
    return workflow._observe("strategy_four", collect, session=day, target_session=target, account_id=account)


def _wait_guard(workflow, account, day, target):
    try:
        return _coverage_guard(workflow, account, day, target)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _coverage_guard(workflow, account, day, target):
    # Hash only inputs that can invalidate this negative result. Unrelated market
    # writes do not make a missing SH/SZ directory appear.
    from china_stock_sim.strategies.strategy_four_contract import definition

    book, now = workflow.ledger, workflow._now()
    collector = DisclosureCollector(workflow.root, clock=workflow.clock)
    state = collector.exhausted_state(day, target)
    if not state:
        return None
    start = (date.fromisoformat(day) - timedelta(days=14)).isoformat()
    local = workflow.market.calendar(start=start, end=target, knowledge_cutoff=now.isoformat())
    if not local.ready:
        return None
    calendar = TradingCalendar(local.data)
    window, following = calendar.window(day, 3), calendar.next_session(day)
    if (not window.ready or len(window.data) != 3 or window.data[-1] != day
            or not following.ready or following.data != target):
        return None
    size, primary, earlier = _windows(workflow, account, day, target, now)
    if primary != window.data[0]:
        return None
    wait = collector.exhausted_wait(state, primary, now)
    if not wait:
        return None
    revision = book.revision_state(account)
    policy = book.get_account_policy(account, target)
    current = definition()["implementation_hash"]
    if policy["definition"]["implementation_hash"] != current:
        return None
    stat = workflow.settings.database.stat()
    key = policy_digest([account, day, target, revision, current, policy["policy_hash"],
                         stat.st_dev, stat.st_ino, size, earlier, window.data, now.date().isoformat(), wait,
                         options(workflow.settings), workflow.settings.raw["execution"]])
    return key, wait


def _idle_account(workflow, account, day, target):
    book = workflow.ledger
    needed = book.required_market_inputs(account, day)
    if any(needed[k] for k in ("holdings", "pending_orders", "pending_actions", "pending_event_ranges",
                               "unknown_ranges")):
        return None
    snap = book.report_snapshot(account, target, mode="recent")
    state = resume(book, workflow.root, snap, target, day, workflow._now())
    if (not snap["account"]["can_plan"] or state["holding_theses"]
            or any(e["status"] == "OPEN" for e in state["entry_history"])):
        return None
    prior = state["prior_plan"]
    if prior:
        receipt = book.frozen_plan_receipt(account, target_session=prior["target_session"])
        if receipt["state"] != "READY" or receipt["plan_id"] != prior["plan_id"]:
            return None
        return {"prior_target": prior["target_session"], "prior_receipt": receipt}
    return {}


def _same_wait_record(task, identity, book, account, stamp):
    # Incomplete or obsolete journal data must fall through to a full evaluation.
    if not isinstance(task, dict) or task.get("state") != "WAITING":
        return False
    row = task.get("result")
    if not isinstance(row, dict) or row.get("guard") != identity:
        return False
    try:
        observed = aware_time(row["observed"])
        if observed != aware_time(task["recorded_at"]) or observed > stamp:
            return False
        prior = row["idle_account"]
        if prior == {}:
            return True
        if not isinstance(prior, dict) or set(prior) != {"prior_target", "prior_receipt"}:
            return False
        date.fromisoformat(prior["prior_target"])
        receipt = prior["prior_receipt"]
        return (isinstance(receipt, dict) and receipt.get("state") == "READY"
                and book.frozen_plan_receipt(account, target_session=prior["prior_target"]) == receipt)
    except (ValueError, TypeError, KeyError):
        return False


def _plan(workflow, account, day, target, download):
    book = workflow.ledger
    receipt = book.frozen_plan_receipt(account, target_session=target)
    if receipt["state"] != "ABSENT":
        existing = _warm_frozen(workflow, account, target, receipt)
        if existing["state"] == "FROZEN":
            return {**existing, "reason": "FROZEN_PLAN_EXISTS"}
        return existing
    cutoff = aware_time(target + "T09:00:00+08:00")
    if workflow._now() >= cutoff:
        receipt = workflow.days.missing_plan(account, target, "MISSED_CUTOFF")
        return (
            {"state": "MISSED_CUTOFF", "reason": "MISSED_CUTOFF"} if _success(receipt) else receipt
        )
    collection = {}
    # Prepared or proposed decisions already bind their own inputs; recovery must not spend a fresh batch.
    existing = _reusable_binding(book, account, target)
    guard = None
    wait_key = f"s4-coverage:{account}:{target}"
    if not existing and download and workflow.scheduled and workflow.settings.raw["market"]["enabled"]:
        guard = _wait_guard(workflow, account, day, target)
    if guard:
        identity, details = guard
        prior = workflow.journal.get_task(wait_key) or {}
        collection = {k: v for k, v in details.items() if k != "quota"}
        collection.update(collection_state="PARTIAL", collection_reason="TARGET_BUDGET_EXHAUSTED",
                          requests_this_run=0)
        stamp = workflow._now()
        collection["required_evidence"] = required_evidence(
            {**details, "reason": "TARGET_BUDGET_EXHAUSTED"}, {}, target, stamp)
        if (stamp < cutoff and _same_wait_record(prior, identity, book, account, stamp)
                and _wait_guard(workflow, account, day, target) == guard
                and not book.get_strategy_decision_binding(account, decision_id=decision_identity(account, target))
                and book.frozen_plan_receipt(account, target_session=target)["state"] == "ABSENT"
                and workflow._now() < cutoff):
            return {"state": "WAITING_INPUT", "reason": "DISCOVERY_COVERAGE_PENDING", **collection}
        if _idle_account(workflow, account, day, target) is None:
            guard = None
    app = StrategyFourApplication(
        workflow.settings, market=workflow.market, ledger=book, clock=workflow.clock
    )
    result = None
    if download and workflow.scheduled and not guard and not existing:
        path = workflow.root / "data/state/disclosures" / f"target-{target}.json"
        state = state_value(path, {})
        if state.get("directories", 0) >= target_limit(state, "directories") and _budget(workflow, cutoff) >= 5:
            # Newly arrived local proof can complete the plan without a network refresh.
            result = app.publish(account, target, execution=workflow.execution)
    if (not existing and not guard and (result is None or result["state"] == "WAITING_INPUT")
            and download and workflow.settings.raw["market"]["enabled"]
            and (seconds := _budget(workflow, cutoff)) > DECISION_RESERVE):
        collection = _collect(workflow, account, day, target, seconds)
        # Recheck the actual daily proofs, even for an unchanged checkpoint.
        # At most one continuation, inside the original deadline and provider backoff.
        if workflow.scheduled and not existing:
            now = workflow._now()
            _, primary, _ = _windows(workflow, account, day, target, now)
            if primary:
                gaps = _directory_gaps(workflow, primary, now)
                if gaps is not None:
                    collection["missing_windows"] = gaps
                left = _budget(workflow, cutoff)
                recoverable = collection.get("blocker") in {"DOCUMENT_PENDING", "MARKET_INPUT_NOT_COMPLETE"}
                if (left >= DECISION_RESERVE + 15 and (gaps or recoverable) and collection.get("advanced")
                        and not collection.get("next_retry_at") and not collection.get("source_cooldowns")
                        and collection.get("collection_state") == "PARTIAL"):
                    prior = collection
                    collection = _collect(workflow, account, day, target, min(left, seconds))
                    for key in ("requests_this_run", "disclosure_pdf_requests", "disclosure_bytes"):
                        collection[key] = prior.get(key, 0) + collection.get(key, 0)
                    collection["advanced"] = True
                    collection["preflight_retry"] = True
        if collection.get("advanced") or collection.get("requests_this_run"):
            result = None
    if result is None:
        if _budget(workflow, cutoff) < 5:
            return _pending("S4_DECISION_RESERVE_EXHAUSTED", **collection)
        result = app.publish(account, target, execution=workflow.execution)
    if result["state"] == "FROZEN":
        result = _warm_frozen(workflow, account, target, {"state": "UNAVAILABLE"})
    reason = result.get("reason")
    if result["state"] != "FROZEN":
        reasons = result.get("reasons", ())
        code = reasons[0].get("kind") if reasons and isinstance(reasons[0], dict) else None
        reason = (
            code
            if isinstance(code, str) and code.isascii() and code.replace("_", "").isalnum()
            else result["state"]
        )
        if reason == "DISCLOSURE_INPUT_PENDING" and not collection.get("required_evidence"):
            gaps = [{"kind": "DOCUMENT_FIELDS_PENDING", "scope": [item["code"]],
                     "evidence_reason": reason} for item in reasons if isinstance(item, dict)
                    and item.get("kind") == reason and isinstance(item.get("code"), str)]
            if gaps:
                collection.update(blocker=reason, wake_condition="NEW_SOURCE_OR_DOCUMENT_REQUIRED",
                                  required_evidence=required_evidence({"issues": gaps}, {}, target, workflow._now()))
    if (guard and result["state"] == "WAITING_INPUT" and reason == "DISCOVERY_COVERAGE_PENDING"
            and (idle := _idle_account(workflow, account, day, target)) is not None
            and _wait_guard(workflow, account, day, target) == guard):
        now = workflow._now()
        workflow.journal.save_task(wait_key, now=now, state="WAITING",
                                   result={"guard": guard[0], "observed": now.isoformat(),
                                           "idle_account": idle, **collection})
    return {
        "state": result["state"],
        "plan_id": result.get("plan_id"),
        "reason": reason,
        **collection,
    }


def _work(workflow, account, primary, download):
    day, target = primary["session"], primary["target_session"]
    if workflow.ledger.get_account_policy(account, target)["policy"]["strategy_id"] != "S4":
        return {"state": "INVALID_INPUT", "reason": "S4_ACCOUNT_STRATEGY_MISMATCH"}
    start = workflow.ledger.revision_state(account)["simulation_start_session"]
    if not start or start > target:
        return {"state": "SKIPPED", "reason": "ACCOUNT_NOT_ACTIVATED"}
    if not workflow.settings.raw["execution"]["enabled"]:
        return {"state": "SKIPPED", "reason": "EXECUTION_DISABLED"}
    historical_requests = 0
    # Reuse the actual date range needed by the legacy account recovery routine.
    if start <= day:
        schedule = workflow._schedule()
        if (
            schedule["state"] != "READY"
            or schedule["completed_session"] != day
            or schedule["planning_target"] != target
        ):
            return _pending("S4_CALENDAR_CHANGED")
        if (workflow.due_reuse is None or workflow.ledger.get_plan_header(account, target_session=target)
                 or not workflow.due_reuse.confirmed_empty(account, schedule)):
            review = workflow._refresh_inputs(account, day)
            if not _success(review):
                return _pending("S4_INPUT_REVIEW_PENDING")
        due = workflow._due(account, schedule)
        if due:
            result = _settle(workflow, account, due[0], schedule, download)
            historical_requests = result.get("requests_this_run", 0)
            if not _success(result) or workflow._due(account, schedule):
                return _pending("S4_SETTLEMENT_PENDING", requests_this_run=historical_requests)
    waiting = current_wait(workflow, account, day, target) if workflow.scheduled and download else None
    if waiting:
        return {**waiting, 'requests_this_run': historical_requests}
    if _budget(workflow) < 1:
        return _pending("S4_ROUND_BUDGET_EXHAUSTED", requests_this_run=historical_requests)
    plan = workflow._observe(
        "plan",
        lambda: _plan(workflow, account, day, target, download),
        session=day,
        target_session=target,
        account_id=account,
    )
    return {**plan, "requests_this_run": historical_requests + plan.get("requests_this_run", 0)}


def current_wait(workflow, account, day, target):
    if workflow._now() >= aware_time(target + "T09:00:00+08:00"):
        return None
    guard = _wait_guard(workflow, account, day, target)
    if not guard:
        return None
    prior = workflow.journal.get_task(f"s4-coverage:{account}:{target}") or {}
    if (_same_wait_record(prior, guard[0], workflow.ledger, account, workflow._now())
            and not workflow.ledger.get_strategy_decision_binding(
                account, decision_id=decision_identity(account, target))):
        return {"state": "WAITING_INPUT", "reason": "DISCOVERY_COVERAGE_PENDING",
                "account_id": account, "requests_this_run": 0,
                **{k: v for k, v in guard[1].items() if k != "quota"}}
    return None


def cutoff_receipt(workflow, target):
    configured = options(workflow.settings)
    if not configured or not target or not workflow.settings.raw["execution"]["enabled"]:
        return None
    account = configured[0]
    if workflow._now() < aware_time(target + "T09:00:00+08:00"):
        return None
    start = workflow.ledger.revision_state(account)["simulation_start_session"]
    if not start or start > target or workflow.ledger.get_plan_header(account, target_session=target):
        return None
    if workflow.ledger.get_account_policy(account, target)["policy"]["strategy_id"] != "S4":
        return {"state": "INVALID_INPUT", "reason": "S4_ACCOUNT_STRATEGY_MISMATCH"}
    return workflow.days.missing_plan(account, target, "MISSED_CUTOFF")


def planning_status(workflow, target):
    return report_planning_status(workflow.settings, workflow.ledger, workflow.journal, target, workflow._now())


def report_planning_status(settings, ledger, journal, target, now):
    configured = options(settings)
    if not target or not configured:
        return None
    account = configured[0]
    start = ledger.revision_state(account)["simulation_start_session"]
    if not start or start > target:
        return None
    cutoff = aware_time(target + "T09:00:00+08:00")
    gaps = []
    if ledger.get_plan_header(account, target_session=target):
        state = "FROZEN"
    elif (absence := ledger.no_plan_status(account, target)) and absence.get("status") == "MISSED_CUTOFF":
        state = "MISSED_CUTOFF"
    elif absence and absence.get("status") == "MODEL_FAILED" and now < cutoff:
        state = "MODEL_FAILED"
    elif now >= cutoff:
        state = "MISSED_PENDING"
    else:
        data = state_value(settings.root / "data/state/disclosures" / f"target-{target}.json", {})
        observation = data.get("last_result") or {}
        gaps = observation.get("missing_windows", [])
        if data.get("directories", 0) >= target_limit(data, "directories"):
            wait = (journal.get_task(f"s4-coverage:{account}:{target}") or {}).get("result", {})
            sampled = wait.get("observed")
            if (sampled and wait.get("missing_windows") and
                    aware_time(sampled) >= aware_time(data.get("last_progress_at") or sampled)):
                gaps = wait["missing_windows"]
        state = "WAITING_EVIDENCE" if gaps and data.get("directories", 0) >= target_limit(data, "directories") else "PENDING"
        if (state == "PENDING" and data.get("target") == target
                and observation.get("target") == target and observation.get("state") == "PARTIAL"):
            if observation.get("reason") == "WAIT_FOR_NEW_DISCLOSURE_OR_DATE":
                state = "WAITING_SOURCE"
            elif observation.get("next_retry_at"):
                state = "RETRY_PENDING"
    return {"account": account, "target": target, "state": state, "gaps": gaps}


def _daytime_prewarm(workflow, day, target=None):
    now = workflow._now()
    if (not workflow.scheduled or not workflow.settings.raw["market"]["enabled"]
            or not 9 <= now.hour < 18 or _budget(workflow) < DECISION_RESERVE + 31):
        return {}
    account = options(workflow.settings)[0]
    _, primary, earlier = _windows(workflow, account, day, target or now.date().isoformat(), now)
    if not primary:
        return {}
    end = now.date() - timedelta(days=1)
    first = date.fromisoformat(earlier or primary)
    collector = DisclosureCollector(workflow.root, clock=workflow.clock)
    # Each prewarm call still consumes at most ten finished dates. Walk forward
    # across a long closure using published directory evidence as the cursor.
    while first <= end - timedelta(days=10):
        if any(collector.store.current_coverage(m, first.isoformat(), first.isoformat(), now) is None
               for m in ("SH", "SZ")):
            end = min(end, first + timedelta(days=9))
            break
        first += timedelta(days=1)
    start = first.isoformat()
    if start > end.isoformat():
        return {}
    seconds = min(120, _budget(workflow) - DECISION_RESERVE)
    if seconds < 31:
        return {}
    stats = collector.prewarm(
        start=start, end=end.isoformat(), download=True, budget_seconds=seconds,
        monotonic_deadline=min(workflow.deadline, monotonic() + seconds))
    return {"prewarm_state": stats["state"], "prewarm_missing": stats["missing_windows"],
            "prewarm_requests": (stats.get("round") or {}).get("directories", 0)}


def optional_round(workflow, primary, download):
    """Keep the completed primary outcome independent of optional work failures."""
    try:
        configured = options(workflow.settings)
    except ValueError:
        return {"state": "INVALID_INPUT", "reason": "S4_CONFIGURATION_INVALID"}
    if configured is None:
        return None
    account, max_seconds = configured
    day, target = primary["session"], primary.get("target_session")

    def run():
        began = monotonic()
        main_deadline = workflow.deadline
        workflow.deadline = min(main_deadline, began + max_seconds)
        try:
            with ledger_write_budget(workflow.deadline):
                if primary["state"] != "COMPLETE" or not target:
                    result = {"state": "SKIPPED", "reason": "S4_PRIMARY_WORK_PENDING"}
                elif _budget(workflow) < 5:
                    result = _pending("S4_ROUND_BUDGET_EXHAUSTED")
                else:
                    prewarm = {}
                    if download:
                        try:
                            prewarm = _daytime_prewarm(workflow, day, target)
                        except (RuntimeError, ValueError, OSError):
                            prewarm = {"prewarm_state": "UNAVAILABLE"}
                    result = _work(workflow, account, primary, download)
                    requests = result.get("requests_this_run", 0)
                    seen = set()
                    while (workflow.scheduled and download and not getattr(workflow, "single_s4_slice", False)
                           and result.get("state") == "WAITING_INPUT"
                           and result.get("advanced") and result.get("progress_key") not in seen
                           and result.get("requests_this_run", 0) and not result.get("next_retry_at")
                           and not result.get("collection_reason") and result.get("remaining_seconds", 0) > DECISION_RESERVE
                           and result.get("collection_state") == "PARTIAL"
                           and main_deadline - monotonic() > DECISION_RESERVE + 10):
                        seen.add(result["progress_key"])
                        current = workflow._schedule()
                        if (current.get("planning_target") != target or not current.get("plan_allowed")
                                or current.get("completed_session") != day):
                            break
                        workflow.deadline = min(main_deadline, monotonic() + max_seconds)
                        with ledger_write_budget(workflow.deadline):
                            result = _work(workflow, account, primary, download)
                        requests += result.get("requests_this_run", 0)
                    result["requests_this_run"] = requests
                    result.update(prewarm)
        except Exception as exc:
            failure = safe_error(exc)
            result = {"state": "FAILED", "reason": "S4_WORKFLOW_FAILED",
                      "failure_code": failure.get("reason"), "exception_type": type(exc).__name__}
        finally:
            workflow.deadline = main_deadline
        return {
            **result,
            "account_id": account,
            "session": day,
            "target_session": target,
            "elapsed_ms": round((monotonic() - began) * 1000),
        }

    return workflow._observe(
        "strategy_four", run, session=day, target_session=target, account_id=account
    )


def inspect_optional(workflow, target):
    try:
        configured = options(workflow.settings)
        if configured is None:
            return None
        account, seconds = configured
        info = {"account_id": account, "target_session": target, "budget_seconds": seconds}
        if target is None:
            return {**info, **_pending("S4_CALENDAR_PENDING")}
        policy = workflow.ledger.get_account_policy(account, target)["policy"]
        if policy["strategy_id"] != "S4":
            return {**info, "state": "INVALID_INPUT", "reason": "S4_ACCOUNT_STRATEGY_MISMATCH"}
        receipt = workflow.ledger.frozen_plan_receipt(account, target_session=target)
        return {**info, "state": receipt["state"], "plan_id": receipt.get("plan_id")}
    except Exception:
        return _pending("S4_STATUS_UNAVAILABLE")
