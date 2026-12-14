"""Command boundaries, legal switches and configuration rejection before IO."""

import json

import pytest
from execution_fixtures import execution_book
from test_strategy_acceptance import strategy_world, tree_state
from test_workflow_application import application

from china_stock_sim.application.workflow import WorkflowApplication
from china_stock_sim.cli import main
from china_stock_sim.config import load_settings

assert execution_book and strategy_world


def test_workflow_cli_inspection_is_read_only_and_disabled_runs_only_record_observations(strategy_world, capsys, monkeypatch):
    book, make_strategy, model = strategy_world
    app = WorkflowApplication(book.settings, market=book.market, ledger=book,
        strategy=make_strategy(), clock=lambda: book.test_now[0], test_mode=True)
    monkeypatch.setattr('china_stock_sim.application.workflow_cli.WorkflowApplication', lambda settings: app)
    before = tree_state(book.root)
    assert main(['--root', str(book.root), 'workflow-inspect']) == 0
    inspected = json.loads(capsys.readouterr().out)
    assert inspected['read_only'] is True
    assert inspected['configuration']['scheduled_enabled'] is False
    assert tree_state(book.root) == before
    assert main(['--root', str(book.root), 'workflow-run', '--download', '--scheduled']) == 0
    assert json.loads(capsys.readouterr().out)['state'] == 'DISABLED'
    assert main(['--root', str(book.root), 'workflow-run']) == 0
    assert json.loads(capsys.readouterr().out)['state'] == 'DISABLED'
    after = tree_state(book.root)
    assert all(after[path] == value for path, value in before.items())
    allowed = ('logs/runtime', 'data/normalized/runtime-evidence')
    assert all(any(path == prefix or path.startswith(prefix + '/') for prefix in allowed)
               or path in {'data/state/runtime-observation/workflow.json','data/state/runtime-observation/workflow.lock'}
               or path in {'logs', 'data', 'data/normalized','data/state/runtime-observation'} and after[path] == 'directory'
               for path in after.keys() - before.keys())
    records = list((book.root / 'logs/runtime').glob('*/*.jsonl'))
    assert len(records) == 2
    assert all(json.loads(path.read_text().splitlines()[-1])['result_state'] == 'DISABLED'
               for path in records)
    assert not model.calls


def test_workflow_cli_explicit_run_uses_same_application_and_public_ledger(strategy_world, monkeypatch, capsys):
    book, app, model = application(strategy_world)
    # A controlled clock/model is available only in this isolated application's fixture.
    monkeypatch.setattr('china_stock_sim.application.workflow_cli.WorkflowApplication', lambda settings: app)
    assert main(['--root', str(book.root), 'workflow-run']) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['state'] == 'COMPLETE'
    assert book.get_plan('LLM', target_session='2026-10-30')
    assert len(model.calls) == 1
    assert main(['--root', str(book.root), 'workflow-run']) == 0
    capsys.readouterr()
    assert len(model.calls) == 1


def test_clock_and_backdated_session_are_not_cli_overrides(strategy_world):
    book, _, model = strategy_world
    before = tree_state(book.root)
    for option in ('--now', '--as-of', '--target-session'):
        with pytest.raises(SystemExit) as error:
            main(['--root', str(book.root), 'workflow-run', option, '2026-10-01'])
        assert error.value.code == 2
    assert tree_state(book.root) == before
    assert not model.calls


def test_legal_enabled_configuration_does_not_itself_install_or_activate(project):
    path = project / 'configs/default.toml'
    path.write_text(path.read_text().replace('enabled = false', 'enabled = true'))
    before = tree_state(project)
    settings = load_settings(project)
    assert settings.raw['schedule']['enabled'] is True
    assert settings.raw['execution']['enabled'] is True
    assert tree_state(project) == before
    assert not settings.database.exists()


@pytest.mark.parametrize('old,new', [
    ('daily_start = "18:10"', 'daily_start = "17:00"'),
    ('plan_cutoff = "09:00"', 'plan_cutoff = "09:01"'),
    ('awake_check_minutes = 15', 'awake_check_minutes = 0'),
    ('awake_check_minutes = 15', 'awake_check_minutes = true'),
    ('max_sessions_per_run = 20', 'max_sessions_per_run = 501'),
    ('max_run_seconds = 3600', 'max_run_seconds = 0'),
    ('retry_minutes = 15', 'retry_minutes = 1.5'),
    ('enabled = false', 'enabled = "false"'),
])
def test_invalid_workflow_configuration_rejected_without_runtime_write(project, old, new):
    path = project / 'configs/default.toml'
    path.write_text(path.read_text().replace(old, new, 1))
    before = tree_state(project)
    with pytest.raises(ValueError):
        load_settings(project)
    assert tree_state(project) == before


def test_scheduled_handoff_releases_writer_and_stops_at_unchanged_progress(settings, monkeypatch):
    from argparse import Namespace
    from datetime import datetime

    from china_stock_sim.application import workflow_cli
    from china_stock_sim.application.workflow import WorkflowApplication
    from china_stock_sim.scheduler.workspace import writer_lock

    settings.raw['market']['enabled'] = settings.raw['schedule']['enabled'] = True
    now = datetime.fromisoformat('2026-11-27T12:00:00+08:00')
    app = WorkflowApplication(settings, clock=lambda: now, test_mode=True)
    calls = []
    original = app.run
    def run(**kwargs):
        with writer_lock(settings):
            calls.append(len(calls))
        return original(**kwargs)
    def partial(download):
        app.continuation_units = [['backup-finish:A', 12, 'evidence']]
        return {'state': 'PARTIAL'}
    monkeypatch.setattr(app, 'run', run)
    monkeypatch.setattr(app, '_run', partial)
    monkeypatch.setattr(workflow_cli, 'WorkflowApplication', lambda _: app)
    result, _ = workflow_cli.execute(Namespace(command='workflow-run', scheduled=True, download=False), settings.root)
    assert len(calls) == 2 and not result.get('continue_work')
    saved = app.journal.get_task('workflow-continuation')['result']
    assert saved['state'] == 'IDLE' and saved['previous_run'] != saved['run_id']


def test_cutoff_timer_waits_once_only_for_a_concrete_predeadline_condition(settings, monkeypatch):
    from datetime import datetime, timedelta
    from types import SimpleNamespace

    from china_stock_sim.application import workflow_cli as cli
    from china_stock_sim.scheduler.workspace import writer_lock
    now=[datetime.fromisoformat('2026-12-02T08:52:00+08:00')]
    clock=[100.]
    monkeypatch.setattr(cli,'monotonic',lambda:clock[0])
    arrived=[]
    def sleep(seconds):
        with writer_lock(settings):
            arrived.append(seconds)
        clock[0]+=seconds
        now[0]+=timedelta(seconds=seconds)
    monkeypatch.setattr(cli,'sleep',sleep)
    app=SimpleNamespace(settings=settings,_now=lambda:now[0],invocation_deadline=1000)
    waiting=dict(state='PARTIAL',target_session='2026-12-02',steps=[
        dict(state='WAITING',reason='SOURCE_COOLDOWN',next_retry_at='2026-12-02T08:55:00+08:00')])
    assert cli.cutoff_wake(app,waiting,False)
    assert arrived==[180] and not cli.cutoff_wake(app,waiting,True)
    waiting['steps'][0]['next_retry_at']='2026-12-02T09:00:00+08:00'
    assert not cli.cutoff_wake(app,waiting,False)
    waiting['steps'][0].update(reason='STEP_FAILED',next_retry_at='2026-12-02T08:59:00+08:00')
    assert not cli.cutoff_wake(app,waiting,False)


def test_scheduled_rollover_finishes_old_run_then_reselects_current_exchange_day(
    settings, monkeypatch
):
    from argparse import Namespace
    from datetime import datetime
    from types import SimpleNamespace

    from china_stock_sim.application import workflow_cli as cli
    from china_stock_sim.scheduler.workspace import writer_lock

    old, today, tomorrow = "2026-12-02", "2026-12-03", "2026-12-04"
    clock = [datetime.fromisoformat(today + "T18:00:04+08:00")]
    tick = [100.0]
    calls = []
    events = []
    app = SimpleNamespace(settings=settings, _now=lambda: clock[0])

    def schedule():
        with writer_lock(settings):
            return dict(
                state="READY", completed_session=today, planning_target=tomorrow, plan_allowed=True
            )

    def run(**kwargs):
        with writer_lock(settings):
            calls.append((kwargs, app.invocation_deadline - tick[0]))
            if len(calls) == 1:
                clock[0] = datetime.fromisoformat(today + "T18:10:25+08:00")
                tick[0] += 25
                return dict(
                    state="COMPLETE",
                    run_outcome="COMPLETE",
                    run_id="ended-old",
                    session=old,
                    target_session=today,
                    strategy_four={"reason": "S4_CALENDAR_CHANGED"},
                )
            return dict(
                state="COMPLETE",
                run_outcome="COMPLETE",
                run_id="new-evening",
                session=today,
                target_session=tomorrow,
            )

    app.journal = SimpleNamespace(read_current=lambda: {"evenings": {}})
    app._schedule, app.run = schedule, run
    monkeypatch.setattr(cli, "WorkflowApplication", lambda _: app)
    monkeypatch.setattr(cli, "monotonic", lambda: tick[0])
    monkeypatch.setattr(cli, "emit_event", lambda event, **kwargs: events.append((event, kwargs)))
    result, code = cli.execute(
        Namespace(command="workflow-run", scheduled=True, download=True), settings.root
    )
    assert (result["run_id"], code) == ("new-evening", 0)
    assert [v[0] for v in calls] == [{"download": True, "scheduled": True}] * 2
    assert calls[1][1] == settings.raw["schedule"]["max_run_seconds"] - 621
    assert [(k, v["session"], v["target_session"], v["run_id"]) for k, v in events] == [
        ("workflow.target_handoff", old, today, "ended-old")
    ]


@pytest.mark.parametrize(
    "state,eligible,expected",
    [
        ("same", True, False),
        ("unknown", True, False),
        ("new", False, False),
        ("new", True, True),
        ("before", True, False),
        ("rollback", True, False),
        ("expired", True, False),
        ("failed", True, False),
    ],
)
def test_rollover_requires_committed_old_scope_new_calendar_and_remaining_wall(
    settings, monkeypatch, state, eligible, expected
):
    from datetime import datetime, timedelta
    from types import SimpleNamespace

    from china_stock_sim.application import workflow_cli as cli

    day = "2026-12-03"

    def dt(h):
        return datetime.fromisoformat(day + "T" + h + ":00+08:00")

    began = dt("18:00")
    now = {"before": dt("18:09"), "rollback": dt("17:55"), "expired": dt("19:00")}.get(
        state, dt("18:11")
    )
    current = dict(
        state="WAITING_CALENDAR" if state == "unknown" else "READY",
        completed_session="2026-12-02" if state == "same" else day,
        planning_target=day if state == "same" else "2026-12-04",
        plan_allowed=eligible,
    )
    app = SimpleNamespace(
        settings=settings,
        _now=lambda: now,
        _schedule=lambda: current,
        invocation_deadline=999,
        invocation_started_at=began,
        invocation_ends_at=began + timedelta(hours=1),
    )
    app.journal = SimpleNamespace(read_current=lambda: {"evenings": {}})
    monkeypatch.setattr(cli, "monotonic", lambda: 10)
    r = dict(
        state="COMPLETE",
        run_outcome="FAILED_STEP" if state == "failed" else "COMPLETE",
        run_id="committed",
        session="2026-12-02",
        target_session=day,
    )
    assert cli._new_evening(app, r, began) is expected


def test_scheduled_retry_observes_s4_cooldowns_outside_primary_steps_and_allows_progress(
    settings, monkeypatch
):
    from argparse import Namespace
    from datetime import datetime, timedelta
    from types import SimpleNamespace

    from china_stock_sim.application import workflow_cli as cli
    from china_stock_sim.scheduler.workspace import writer_lock

    day, target = "2026-12-03", "2026-12-04"
    clock = [datetime.fromisoformat(day + "T19:15:40+08:00")]
    tick = [100.0]
    calls = []
    waits = []
    source = dict(
        state="WAITING_INPUT",
        reason="DISCOVERY_COVERAGE_PENDING",
        session=day,
        target_session=target,
        source_cooldowns={"cninfo": day + "T19:16:22+08:00", "sse": day + "T19:16:30+08:00"},
        next_retry_at=day + "T19:16:22+08:00",
    )
    app = SimpleNamespace(settings=settings, _now=lambda: clock[0])

    def run(**kwargs):
        with writer_lock(settings):
            calls.append(clock[0])
            r = dict(
                state="PARTIAL",
                session=day,
                target_session=target,
                run_outcome="WAITING",
                run_id="round" + str(len(calls)),
                strategy_four=dict(source),
                steps=[],
            )
            if len(calls) == 2:
                r.update(continue_work=True, continuation_token="newly-persisted-page")
            if len(calls) == 3:
                next_expiry = (clock[0] + timedelta(seconds=30)).isoformat()
                r["strategy_four"].update(
                    source_cooldowns={"sse": next_expiry}, next_retry_at=next_expiry
                )
            return r

    def sleep(seconds):
        with writer_lock(settings):
            waits.append(seconds)
        clock[0] += timedelta(seconds=seconds)
        tick[0] += seconds

    app.run = run
    monkeypatch.setattr(cli, "WorkflowApplication", lambda _: app)
    monkeypatch.setattr(cli, "sleep", sleep)
    monkeypatch.setattr(cli, "monotonic", lambda: tick[0])
    result, code = cli.execute(
        Namespace(command="workflow-run", scheduled=True, download=True), settings.root
    )
    assert code == 2 and result["run_id"] == "round3" and len(calls) == 3 and waits == [42]


@pytest.mark.parametrize(
    "scenario",
    [
        "unattributed",
        "synthetic_gap",
        "expired_before_round",
        "next_tick",
        "unrelated_target",
        "final_step",
        "wrong_cooldown",
        "wall_budget_before_wait",
        "monotonic_before_wait",
        "slept_past_next_tick",
        "slept_past_cutoff",
        "rolled_back",
        "source_matured_during_round",
    ],
)
def test_external_timer_bounds_and_evidence(settings, monkeypatch, scenario):
    from datetime import datetime, timedelta
    from types import SimpleNamespace

    from china_stock_sim.application import workflow_cli as cli

    day, target = "2026-12-03", "2026-12-04"
    now = datetime.fromisoformat(day + "T19:15:40+08:00")
    if scenario == "slept_past_cutoff":
        now = datetime.fromisoformat(target + "T08:54:40+08:00")
    wake = now + timedelta(seconds=15)
    if scenario == "next_tick":
        wake = now.replace(minute=30, second=0)
    if scenario == "expired_before_round":
        wake = now - timedelta(seconds=12)
    if scenario == "source_matured_during_round":
        wake = now - timedelta(seconds=1)
    wall = [now]
    clock = [0.0]
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        wall[0] = {
            "slept_past_next_tick": now.replace(minute=31),
            "rolled_back": now - timedelta(minutes=2),
            "slept_past_cutoff": now.replace(hour=9, minute=0, second=0),
        }.get(scenario, wake)
        clock[0] += seconds

    app = SimpleNamespace(
        settings=settings,
        _now=lambda: wall[0],
        invocation_deadline=5 if scenario == "monotonic_before_wait" else 500,
        invocation_started_at=now - timedelta(seconds=10),
        invocation_ends_at=now
        + timedelta(seconds=5 if scenario == "wall_budget_before_wait" else 1500),
    )
    monkeypatch.setattr(cli, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cli, "sleep", sleep)
    src = {
        "state": "FROZEN" if scenario == "final_step" else "WAITING_INPUT",
        "reason": "DISCOVERY_COVERAGE_PENDING",
        "next_retry_at": wake.isoformat(),
        "source_cooldowns": {"sse": wake.isoformat()},
        "target_session": day if scenario == "unrelated_target" else target,
    }
    if scenario in {"unattributed", "synthetic_gap"}:
        src["source_cooldowns"] = {}
        if scenario == "unattributed":
            src["reason"] = "STEP_COOLDOWN"
    if scenario == "wrong_cooldown":
        src["source_cooldowns"] = {"sse": (wake + timedelta(minutes=1)).isoformat()}
    result = dict(state="PARTIAL", session=day, target_session=target, steps=[src])
    actual = cli.cutoff_wake(app, result, False, now - timedelta(seconds=2))
    assert actual is (scenario == "source_matured_during_round")
    assert waits == (
        [15] if scenario in {"slept_past_cutoff", "slept_past_next_tick", "rolled_back"} else []
    )


@pytest.mark.parametrize(
    "which", ["same_run", "earlier_inner_same_invocation", "different_process"]
)
def test_last_necessary_target_keeps_its_own_normal_process_end(settings, monkeypatch, which):
    from datetime import datetime
    from types import SimpleNamespace

    from china_stock_sim.application import workflow_cli as cli

    morning = "2026-12-03"

    def dt(h):
        return datetime.fromisoformat(morning + "T" + h + ":00+08:00")

    token = [morning, "real-outer"]
    owner = {
        "run_id": "this-run" if which == "same_run" else "earlier-run",
        "invocation": token if which == "earlier_inner_same_invocation" else [morning, "different"],
    }
    app = SimpleNamespace(
        settings=settings,
        _now=lambda: dt("18:11"),
        invocation_deadline=999,
        journal=SimpleNamespace(
            read_current=lambda: {"evenings": {morning: {"last_necessary_run": owner}}}
        ),
        _schedule=lambda: {
            "state": "READY",
            "plan_allowed": True,
            "completed_session": morning,
            "planning_target": "2026-12-04",
        },
    )
    monkeypatch.setattr(cli, "invocation_location", lambda: token)
    monkeypatch.setattr(cli, "monotonic", lambda: 1)
    result = {
        "state": "COMPLETE",
        "run_outcome": "COMPLETE",
        "run_id": "this-run",
        "session": "2026-12-02",
        "target_session": morning,
    }
    assert cli._new_evening(app, result, dt("18:00")) is (which == "different_process")


@pytest.mark.parametrize(
    "wall_left,awake_left,reserve,expected_calls",
    [(1.043, 1.043, 3.0, 1), (12, 3, 3.0, 1), (3, 12, 3.0, 1),
     (8, 8, 8.5, 1), (8, 8, 3.0, 2), (1.043, 1.043, 0, 2)],
)
def test_archive_only_continuation_can_afford_its_checkpoint(
    settings, monkeypatch, wall_left, awake_left, reserve, expected_calls
):
    from argparse import Namespace
    from datetime import datetime, timedelta
    from types import SimpleNamespace

    from china_stock_sim.application import workflow_cli as cli

    begin = datetime.fromisoformat("2026-12-04T05:15:04.796029+08:00")
    now, tick, calls = [begin], [100.0], []
    app = SimpleNamespace(settings=settings, _now=lambda: now[0])

    def run(**kwargs):
        calls.append(now[0])
        if len(calls) > 1:
            return dict(state="COMPLETE", run_id="serviced", run_outcome="COMPLETE")
        now[0] = app.invocation_ends_at - timedelta(seconds=wall_left)
        tick[0] = app.invocation_deadline - awake_left
        return dict(state="PARTIAL", run_id="checkpointed", run_outcome="SAFE_HANDOFF",
                    continue_work=True, continuation_token="committed-cursor",
                    archive_continuation_reserve=reserve, session="2026-12-03",
                    target_session="2026-12-04")

    app.run = run
    monkeypatch.setattr(cli, "WorkflowApplication", lambda _: app)
    monkeypatch.setattr(cli, "monotonic", lambda: tick[0])
    result, code = cli.execute(Namespace(command="workflow-run", scheduled=True, download=True), settings.root)
    assert len(calls) == expected_calls
    if expected_calls == 1:
        assert (result["run_id"], result["run_outcome"], code) == ("checkpointed", "SAFE_HANDOFF", 2)
        assert not result["continue_work"] and result["continuation_token"] == "committed-cursor"
        assert result["handoff_reason"] == "NEXT_SCHEDULED_OPPORTUNITY"
    else:
        assert result["run_id"] == "serviced" and code == 0
