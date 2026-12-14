"""Whole-stage start visibility without changing financial orchestration."""

from time import monotonic
from types import SimpleNamespace

import pytest

from china_stock_sim.application.workflow import WorkflowApplication
from china_stock_sim.application.workflow_observation import stage_outcome
from china_stock_sim.scheduler.state import WorkflowJournal

NOW = '2026-11-02T10:00:00+08:00'


@pytest.mark.parametrize('phase,result,state', [
    ('close', {'receipt': {'state': 'APPLIED'}, 'statement': {
        'accounting_status': 'COMPLETE', 'valuation_status': 'PROVISIONAL'}}, 'WAITING_DATA'),
    ('close', None, 'WAITING_DATA'),
    ('close', {'statement': {'accounting_status': 'COMPLETE', 'valuation_status': 'FINAL'}}, 'WAITING_DATA'),
    ('entitlements_before', {'actions': [{'result': {'state': 'FAILED'}}]}, 'FAILED'),
    ('entitlements_after', {'registrations': [], 'registration_wait': 'UNRESOLVED'}, 'WAITING_DATA'),
    ('entitlements_after', {'actions': [{'result': {'state': 'WAITING_DATA'}}]}, 'WAITING_DATA'),
    ('entitlements_before', {'registrations': [], 'actions': []}, 'SKIPPED'),
])
def test_subphase_does_not_confuse_persisted_operation_with_finished_business(phase, result, state):
    assert stage_outcome(phase, result)['state'] == state


def observed_app(settings, now=NOW):
    app = object.__new__(WorkflowApplication)
    app.settings, app.run_id = settings, 'observed'
    app.observing = True
    app._round_scopes = set()
    app.scheduled = False
    app.journal = WorkflowJournal(settings)
    app.clock = lambda: now
    app.deadline = monotonic() + 60
    app.observation_context = {'business_session': '2026-10-30', 'target_session': '2026-11-02'}
    app.journal.start(app.run_id, now=now)
    return app


@pytest.mark.parametrize(('at', 'collection_budget'), [('08:45:00', 60), ('08:58:00', 0)])
def test_scheduled_tick_reserves_cutoff_time_before_starting_cold_report(settings, at, collection_budget):
    app = observed_app(settings, now='2026-11-02T' + at + '+08:00')
    app.scheduled = True
    settings.raw['strategies']['s1']['enabled'] = True
    app.steps = []
    schedule = {'state': 'READY', 'completed_session': '2026-10-30',
                'planning_target': '2026-11-02', 'plan_allowed': True}
    app._schedule = lambda: schedule
    app._accounts = lambda: [{'account_id': 'S1'}]
    calls = []
    app.ledger = SimpleNamespace(
        revision_state=lambda _: {'simulation_start_session': '2026-10-30'},
        get_plan_header=lambda *args, **kwargs: {'plan_id': 'p'} if 'plan' in calls else None,
        get_account_policy=lambda *args: {'policy': {'strategy_id': 'S1'}, 'definition': {'uses_model': False}})
    app._remaining = lambda: 60
    app._collect = lambda *args, **kwargs: calls.append(('collection_budget', app._data_budget()))
    app._refresh_inputs = lambda *args: {'state': 'ALREADY_APPLIED'}
    app._due = lambda *args: []

    def plan(account, actual):
        assert account == 'S1' and actual == schedule
        calls.append('plan')
        return {'state': 'FROZEN'}

    app._plan = plan
    app._report = lambda **kwargs: calls.append('report')
    app._backup = lambda day: calls.append('backup')
    assert app._run(False)['state'] == 'COMPLETE'
    assert calls == [('collection_budget', collection_budget), 'plan', 'report', 'backup']


@pytest.mark.parametrize('enabled', [True, False])
def test_unfrozen_account_keeps_the_next_scheduled_check_available(settings, enabled):
    app = observed_app(settings, now='2026-11-02T07:45:00+08:00')
    app.scheduled = True
    settings.raw['strategies']['s1']['enabled'] = enabled
    app.steps = []
    app._remaining = lambda: 3600
    app._schedule = lambda: {'state': 'READY', 'completed_session': '2026-10-30',
                             'planning_target': '2026-11-02', 'plan_allowed': True}
    app._accounts = lambda: [{'account_id': 'S1'}]
    app.ledger = SimpleNamespace(
        revision_state=lambda _: {'simulation_start_session': '2026-10-30'},
        get_plan_header=lambda *a, **kw: None,
        get_account_policy=lambda *a: {'policy': {'strategy_id': 'S1'}, 'definition': {'uses_model': False}})
    app._collect = lambda *a, **kw: None
    app._refresh_inputs = lambda *a: {'state': 'ALREADY_APPLIED'}
    app._due = lambda *a: []
    app._plan = lambda *a: {'state': 'WAITING_DATA' if enabled else 'SKIPPED'}
    reports = []
    app._report = lambda **kw: reports.append(kw)

    def backup(day):
        assert app.defer_backup is enabled

    app._backup = backup
    assert app._run(False)['state'] == ('PARTIAL' if enabled else 'COMPLETE')
    assert bool(reports) is not enabled
    assert any(step.get('reason') == 'PLANNING_WINDOW_RESERVED' for step in app.steps) is enabled


@pytest.mark.parametrize('blocked', ['entitlements_before', 'execution', 'entitlements_after', 'close'])
def test_settlement_busy_waits_without_running_any_later_financial_stage(settings, blocked):
    app = observed_app(settings)
    busy = {'state': 'BUSY', 'reason': 'LEDGER_DATABASE_BUSY', 'transaction_phase': 'COMMIT'}
    calls = []

    def step(name, ok, waiting):
        calls.append(name)
        return waiting if name == blocked else ok

    app.days = SimpleNamespace(
        before_execution=lambda *a: step('entitlements_before', {}, {'actions': [{'result': busy}]}),
        after_execution=lambda *a, **kw: step('entitlements_after', {}, {'tax': busy}),
        close=lambda *a: step('close', {}, {'receipt': busy}))
    app.ledger = SimpleNamespace(
        get_plan_header=lambda *a, **kw: {'plan_id': 'frozen'},
        workflow_status=lambda *a, **kw: {'orders': []})
    app.execution = SimpleNamespace(settle=lambda *a, **kw: step(
        'execution', {'state': 'APPLIED'}, {**busy, 'completion_status': 'PARTIAL'}))
    result = app._settle_day('S1', '2026-10-30')
    assert result.items() >= busy.items()
    assert calls[-1] == blocked
    last_phase = phases(app)[-1]
    assert last_phase['phase'] == blocked and last_phase['state'] == 'WAITING'
    assert last_phase['result'].items() >= busy.items()


def test_historical_collection_restarts_at_earlier_already_saved_marker(settings):
    app = observed_app(settings)
    app.steps = []
    settings.raw['market']['enabled'] = True
    settings.raw['execution']['enabled'] = True
    early, late, end = '2026-10-27', '2026-10-28', '2026-10-30'
    remaining = [late]
    settled = []
    refreshed = []
    app._schedule = lambda: {'state': 'READY', 'completed_session': end, 'planning_target': None}
    app._accounts = lambda: [{'account_id': 'S1'}]
    app.ledger = SimpleNamespace(revision_state=lambda _: {'simulation_start_session': early})
    app._due = lambda *a: list(remaining)
    app._collect = lambda *a, **kw: None

    def refresh(*args):
        refreshed.append(args)
        if len(refreshed) == 1 or not remaining:
            return {'state': 'ALREADY_APPLIED'}
        if not settled:
            remaining[:] = [early, late]
        return {'state': 'ALREADY_APPLIED', 'restate_from': remaining[0]}

    def settle(account, day):
        assert day == remaining.pop(0)
        settled.append(day)
        return {'state': 'COMPLETE'}

    app._refresh_inputs = refresh
    app._settle_day = settle
    app._failure_fingerprint = lambda *a: None
    app._report = lambda **kw: None
    app._backup = lambda day: None
    app._plan = lambda *a: {'state': 'SKIPPED'}
    assert app._run(False)['state'] == 'COMPLETE'
    assert settled == [early, late]


def phases(app):
    return app.journal.read()['runs'][app.run_id]['attempts'][-1]['phases']


def test_phase_starts_before_expensive_backup_snapshot_and_verification(settings):
    app = observed_app(settings)
    app._accounts = lambda: [{'account_id': 'a:含冒号'}]
    calls = []
    def snapshot(account):
        assert phases(app)[-1]['phase'] == 'backup'
        assert phases(app)[-1]['state'] == 'RUNNING'
        assert account == 'a:含冒号'
        calls.append('revision')
        return {'account_revision': 1, 'report_revision': 2}
    def verify(backup, *, budget_seconds):
        assert phases(app)[-1]['state'] == 'RUNNING'
        assert calls == ['revision'] and backup == 'existing'
        assert 0 < budget_seconds <= 60
        calls.append('verify')
        return {'state': 'READY'}
    app.ledger = SimpleNamespace(revision_state=snapshot, verify_backup_step=verify,
        report_snapshot=lambda *a: pytest.fail('backup preflight expanded full report'))
    app.journal.get_task = lambda key: {'state': 'COMPLETE', 'result': {'backup_id': 'existing'}}
    assert app._backup('2026-10-30')['state'] == 'SKIPPED'
    assert calls == ['revision', 'verify']
    assert [(p['phase'], p['state']) for p in phases(app)] == [
        ('backup', 'RUNNING'), ('backup', 'SKIPPED')]


def test_exception_preserves_original_failure_and_account_identity(settings):
    app = observed_app(settings)
    def failed():
        raise ValueError('provider error')
    with pytest.raises(ValueError):
        app._observe('input_review', failed, account_id='name:with:colons')
    record = phases(app)[-1]
    assert record['state'] == 'FAILED' and record['account_id'] == 'name:with:colons'
    assert record['session'] == '2026-10-30'


def test_report_nodes_distinct_even_when_both_reuse_existing_report(settings):
    app = observed_app(settings)
    app._accounts = lambda: [{'account_id': 'S1'}]
    calls = []
    def revision(account):
        assert account == 'S1' and phases(app)[-1]['state'] == 'RUNNING'
        calls.append(phases(app)[-1]['phase'])
        return {'report_pending': False}
    app.ledger = SimpleNamespace(revision_state=revision,
        report_snapshot=lambda *a: pytest.fail('report preflight expanded full report'))
    settings.report.parent.mkdir(parents=True)
    settings.report.write_text('existing')
    app._report()
    app._report(phase='report_plan')
    assert calls == ['report_daily', 'report_plan']
    assert [(p['phase'], p['state']) for p in phases(app)][1::2] == [
        ('report_daily', 'SKIPPED'), ('report_plan', 'SKIPPED')]


def test_context_and_phase_do_not_change_legacy_steps_or_financial_database(settings):
    app = observed_app(settings)
    app.journal.context(app.run_id, now=NOW, business_session='2026-10-30', process_birth='birth')
    app._observe('plan', lambda: {'state': 'WAITING', 'reason': 'RETRY_COOLDOWN',
        'next_retry_at': '2026-11-02T10:15:00+08:00'}, account_id='S1')
    attempt = app.journal.read()['runs'][app.run_id]['attempts'][-1]
    assert attempt['metadata']['process_birth'] == 'birth'
    assert attempt['steps'] == [] and not settings.database.exists()
    assert phases(app)[-1]['result']['reason'] == 'RETRY_COOLDOWN'


def test_large_stage_detail_is_bounded_without_changing_actual_result(settings):
    app = observed_app(settings)
    actual = {'state': 'PARTIAL', 'reasons': ['data issue'] * 10000}
    assert app._observe('data', lambda: actual) is actual
    assert phases(app)[-1]['state'] == 'WAITING'
    assert phases(app)[-1]['result']['reason'] == 'PHASE_DETAILS_TRUNCATED'


def test_plan_phase_step_and_actual_call_share_one_fresh_schedule_across_eod(settings):
    app = observed_app(settings)
    old = {'state': 'READY', 'completed_session': '2026-10-30', 'planning_target': '2026-11-02'}
    fresh = {'state': 'READY', 'completed_session': '2026-11-02', 'planning_target': '2026-11-03'}
    schedules = iter([old, old, fresh])
    app._schedule = lambda: next(schedules)
    app._accounts = lambda: [{'account_id': 'S1'}]
    app.ledger = SimpleNamespace(pending_work=lambda account: {'simulation_start_session': '2026-11-02'},
        get_account_policy=lambda *args: {'definition': {'uses_model': False}})
    app._collect = lambda *a, **kw: None
    app._due = lambda *args: []
    app._report = lambda **kw: None
    app._backup = lambda day: None
    app._remaining = lambda: 100
    app.steps = []
    calls, keys = [], []
    def step(key, function, **kwargs):
        keys.append(key)
        return function()
    app._step = step
    app._plan = lambda account, schedule: calls.append(schedule) or {'state': 'WAITING_DATA'}
    app._run(False)
    assert calls == [fresh] and keys == ['plan:2026-11-03:S1']
    assert [(p['session'], p['target_session']) for p in phases(app)] == [
        ('2026-11-02', '2026-11-03'), ('2026-11-02', '2026-11-03')]


@pytest.mark.parametrize('case,owned', [
    ('confirmed', True), ('rechecked', True), ('before_calendar', False),
    ('missing_calendar', False), ('calendar_failed', False), ('changed_calendar', False),
    ('changed_phase_target', False), ('historical_verification', False),
    ('historical_seal', False), ('previous_round', False),
])
def test_failed_round_retains_only_its_own_unambiguous_calendar(settings, monkeypatch, case, owned):
    from argparse import Namespace
    from datetime import datetime

    from china_stock_sim.application import workflow_cli

    day, target = '2026-12-03', '2026-12-04'
    now = [datetime.fromisoformat(day + 'T21:18:31+08:00')]
    rows = [{'date': s, 'is_trading_day': '1'} for s in (day, target, '2026-12-05')]

    class InputError(ValueError):
        code = 'INVALID_INPUT'

    def fail():
        raise InputError()

    def calendar(**kwargs):
        return SimpleNamespace(ready=bool(rows), data=rows)

    settings.raw['market']['enabled'] = settings.raw['schedule']['enabled'] = True
    app = WorkflowApplication(settings, clock=lambda: now[0], market=SimpleNamespace(calendar=calendar), test_mode=True)
    monkeypatch.setattr(workflow_cli, 'WorkflowApplication', lambda settings: app)
    monkeypatch.setattr(workflow_cli, 'load_settings', lambda root: settings)
    cli_args = Namespace(command='workflow-run', download=False, scheduled=True)

    def business(_):
        if case in {'before_calendar', 'previous_round'}:
            fail()
        if case == 'missing_calendar':
            rows.clear()
        app._schedule()
        if case == 'changed_calendar':
            now[0] = datetime.fromisoformat(target + 'T21:18:31+08:00')
            app._schedule()
        if case == 'calendar_failed':
            monkeypatch.setattr(app.market, 'calendar', lambda **kwargs: fail())
            app._schedule()
        if case == 'rechecked':
            app._schedule()
        if case == 'historical_verification':
            monkeypatch.setattr(app.ledger, 'verify_backup_step', lambda *args, **kwargs: fail())
            app._verify_backup('prior-target-capture', prerequisite=True)
        if case == 'historical_seal':
            # The known corrupt capture is a historical queue item with no proven owner in this round.
            app._finish_captured_backup({'backup_id': 'prior-target-capture',
                                         'reason': 'CAPTURED_BACKUP_UNAVAILABLE'}, day)
        app._observe('data', fail, session=day,
                     target_session='2026-12-05' if case == 'changed_phase_target' else None)

    if case == 'previous_round':
        monkeypatch.setattr(app, '_run', lambda download: (app._schedule(), fail()))
        previous, status = workflow_cli.execute(cli_args, settings.root)
        assert status == 2 and previous['target_session'] == target
    monkeypatch.setattr(app, '_run', business)
    result, status = workflow_cli.execute(cli_args, settings.root)
    assert (result['state'], result['reason'], status) == ('FAILED', 'INVALID_INPUT', 2)
    assert (result.get('session'), result.get('target_session')) == ((day, target) if owned else (None, None))
    # A failed observation cannot become the necessary terminal run for a delivery.
    stored = app.journal.read_current()['runs'][result['run_id']]['result']
    assert stored.get('target_session') is None and stored['run_outcome'] == 'WAITING'
