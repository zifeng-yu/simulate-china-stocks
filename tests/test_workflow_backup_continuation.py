"""A verification pause preserves the existing recovery point and creation task."""

from copy import deepcopy
from datetime import datetime, timedelta
from time import monotonic
from types import SimpleNamespace

import pytest

from china_stock_sim.application.workflow import WorkflowApplication
from china_stock_sim.common.policies import policy_digest

NOW = '2026-11-13T12:00:00+08:00'
DAY = '2026-11-12'


def application(settings, *, run_id='first'):
    app = WorkflowApplication(settings, clock=lambda: datetime.fromisoformat(NOW), test_mode=True)
    app.run_id = run_id
    app.deadline = monotonic() + 600
    app.journal.start(run_id, now=NOW)
    app._accounts = lambda: [{'account_id': 'S1'}]
    app.ledger = SimpleNamespace(
        revision_state=lambda account: {'account_revision': 3, 'report_revision': 4},
        backup=lambda **kwargs: pytest.fail('verification wait created a duplicate backup'))
    return app


def seed(app):
    key = 'backup:' + DAY + ':' + policy_digest([['S1', 3, 4]])
    app.journal.save_task(key, now=NOW, state='COMPLETE', result={
        'state': 'COMPLETE', 'backup_id': 'daily-original'})
    return key, deepcopy(app.journal.get_task(key))


@pytest.mark.parametrize('remaining,expected', [(600, 120), (17, 17)])
def test_slice_budget_is_bounded_and_wait_preserves_complete_task(settings, remaining, expected):
    app = application(settings)
    key, original = seed(app)
    app._remaining = lambda: remaining
    app.observing = True
    calls = []

    def verify(backup_id, *, budget_seconds):
        calls.append((backup_id, budget_seconds))
        return {'state': 'WAITING', 'reason': 'BACKUP_VERIFICATION_BUDGET_EXHAUSTED',
                'budget_exhausted': True, 'verification_phase': 'members',
                'verification_progress': {'completed': 16, 'total': 100,
                                          'slice_elapsed_seconds': 120.125, 'slice_overrun_seconds': 0.125}}

    app.ledger.verify_backup_step = verify
    result = app._backup(DAY)
    assert calls == [('daily-original', expected)]
    assert result['state'] == 'WAITING' and result['budget_exhausted']
    assert app.journal.get_task(key) == original
    attempt = app.journal.read()['runs'][app.run_id]['attempts'][-1]
    assert attempt['steps'][-1]['result']['verification_progress']['completed'] == 16
    progress = attempt['steps'][-1]['result']['verification_progress']
    assert progress['slice_elapsed_seconds'] == '120.125'
    assert progress['slice_overrun_seconds'] == '0.125'
    assert attempt['phases'][-1]['result']['verification_progress'] == progress
    assert result['verification_progress']['slice_elapsed_seconds'] == 120.125
    assert app.steps[-1]['backup_id'] == 'daily-original'
    assert app.steps[-1]['verification_phase'] == 'members'


def test_new_workflow_invocation_continues_same_backup_after_wait(settings):
    first = application(settings)
    key, original = seed(first)
    first.ledger.verify_backup_step = lambda *a, **kw: {
        'state': 'WAITING', 'reason': 'BACKUP_VERIFICATION_BUDGET_EXHAUSTED',
        'budget_exhausted': True}
    assert first._backup(DAY)['state'] == 'WAITING'
    first.journal.finish(first.run_id, now=NOW, state='PARTIAL')
    second = application(settings, run_id='second')
    calls = []
    second.ledger.verify_backup_step = lambda identity, **kwargs: (
        calls.append(identity) or {'state': 'READY'})
    assert second._backup(DAY) == {'state': 'SKIPPED', 'reason': 'COMPLETE_BACKUP_ALREADY_EXISTS'}
    assert calls == ['daily-original'] and second.journal.get_task(key) == original


def test_budget_expiring_at_verifier_call_is_zero_not_invalid(settings):
    app = application(settings)
    key, original = seed(app)
    remaining = iter([1, 1, -0.01])
    app._remaining = lambda: next(remaining)
    budgets = []
    app.ledger.verify_backup_step = lambda identity, **kw: (
        budgets.append(kw['budget_seconds']) or {'state': 'WAITING',
            'reason': 'BACKUP_VERIFICATION_BUDGET_EXHAUSTED', 'budget_exhausted': True})
    assert app._backup(DAY)['budget_exhausted']
    assert budgets == [0] and app.journal.get_task(key) == original


@pytest.mark.parametrize('state', ['WAITING', 'UNKNOWN', 'PROGRESS_UNAVAILABLE'])
def test_unfinished_or_unknown_verification_never_replaces_backup(settings, state):
    app = application(settings)
    key, original = seed(app)
    app.ledger.verify_backup_step = lambda *a, **kw: {'state': state}
    assert app._backup(DAY)['state'] == 'WAITING'
    assert app.journal.get_task(key) == original


@pytest.mark.parametrize('state', ['PARTIAL', 'INTEGRITY_ERROR'])
def test_completed_invalid_verification_retains_replacement_behavior(settings, state):
    app = application(settings)
    key, _ = seed(app)
    app.ledger.verify_backup_step = lambda *a, **kw: {'state': state}
    calls = []
    app.ledger.backup = lambda **kwargs: calls.append(kwargs) or {
        'state': 'COMPLETE', 'backup_id': 'daily-replacement'}
    result = app._backup(DAY)
    assert calls == [{'label': 'daily'}] and result['state'] == 'COMPLETE'
    assert result['reasons'][0]['state'] == state
    assert app.journal.get_task(key)['result']['backup_id'] == 'daily-replacement'


def test_new_financial_revision_still_creates_new_backup(settings):
    app = application(settings)
    original_key, original = seed(app)
    app.ledger.revision_state = lambda account: {'account_revision': 4, 'report_revision': 5}
    app.ledger.verify_backup_step = lambda *a, **kw: pytest.fail('verified an unrelated revision')
    app.ledger.backup = lambda **kwargs: {'state': 'COMPLETE', 'backup_id': 'daily-new-revision'}
    assert app._backup(DAY)['backup_id'] == 'daily-new-revision'
    assert app.journal.get_task(original_key) == original


def test_slice_exhaustion_propagates_to_workflow_even_with_run_time_remaining(settings):
    app = application(settings)
    schedule = {'state': 'READY', 'completed_session': DAY, 'planning_target': '2026-11-13'}
    app._schedule = lambda: schedule
    app._collect = lambda *a, **kw: None
    app._refresh_inputs = lambda *a: {'state': 'APPLIED'}
    visits = []
    def no_due(*args):
        visits.append("review")
        return []
    app._due = no_due
    app._report = lambda **kw: None
    app._plan = lambda *a: {'state': 'FROZEN'}
    app._remaining = lambda: 400
    app.ledger.revision_state = lambda account: {'simulation_start_session': '2026-11-02'}
    app.ledger.get_account_policy = lambda *a: {'definition': {'uses_model': False}}

    def pause(day):
        visits.append("archive")
        app.steps.append({'step': 'backup-verify:daily-original', 'state': 'WAITING',
                          'budget_exhausted': True})

    app._backup = pause
    result = app._run(False)
    assert result['state'] == 'PARTIAL' and result['budget_exhausted'] is True
    assert result['run_budget_exhausted'] is False
    assert visits[-2:] == ['review', 'archive']


@pytest.mark.parametrize('remaining,days', [(0, []), (400, [f'2026-11-{d:02d}' for d in range(1, 22)])])
def test_actual_run_time_or_session_limit_is_distinguished_from_slice(settings, remaining, days):
    app = application(settings)
    settings.raw['execution']['enabled'] = False
    app._schedule = lambda: {'state': 'READY', 'completed_session': DAY,
                             'planning_target': '2026-11-13'}
    app._collect = lambda *a, **kw: None
    app._due = lambda *a: days
    app._report = lambda **kw: None
    app._backup = lambda *a: None
    app._plan = lambda *a: {'state': 'FROZEN'}
    app._remaining = lambda: remaining
    app.ledger.revision_state = lambda account: {'simulation_start_session': '2026-11-02'}
    app.ledger.get_account_policy = lambda *a: {'definition': {'uses_model': False}}
    result = app._run(False)
    assert result['state'] == 'PARTIAL'
    assert result['budget_exhausted'] is True and result['run_budget_exhausted'] is True


def test_scheduled_backup_yields_to_finance_retry_cutoff_and_wake(settings, monkeypatch):
    from datetime import timedelta

    from china_stock_sim.application import workflow

    app = application(settings)
    wall = [datetime.fromisoformat('2026-11-12T19:04:00+08:00')]
    tick = [100]
    app.clock = lambda: wall[0]
    monkeypatch.setattr(workflow, 'monotonic', lambda: tick[0])
    app.deadline = 3700
    app.scheduled = True
    reserve = workflow.BACKUP_CHECKPOINT_RESERVE_SECONDS
    assert app._backup_budget() == workflow.MANUAL_BACKUP_SLICE_SECONDS - reserve
    app.evening_finance_pending = True
    assert app._backup_budget() == 0 and app._backup_budget(prerequisite=True) == 30
    app.evening_finance_pending = False
    app.steps.append({'state': 'WAITING', 'next_retry_at': (wall[0] + timedelta(seconds=65)).isoformat()})
    assert app._backup_budget() == 65 - reserve
    wall[0] += timedelta(minutes=20)
    assert app._backup_budget() == 0
    app.archive_deadline = None
    wall[0] = datetime.fromisoformat('2026-11-13T08:59:58+08:00')
    app.planning_deadline = wall[0] + timedelta(seconds=2)
    assert app._backup_budget() == 0


@pytest.mark.parametrize('at, yields', [('16:59:58', False), ('18:09:58', True), ('18:59:58', False)])
def test_backup_yields_only_at_active_schedule_boundaries(settings, at, yields):
    from datetime import timedelta

    from china_stock_sim.application import archive_finance

    app = application(settings)
    now = datetime.fromisoformat(DAY + 'T' + at + '+08:00')
    app.clock = lambda: now
    app.scheduled = True
    schedule = settings.raw['schedule']
    assert (app._backup_budget() == 0) is yields
    assert (archive_finance.boundary(now, schedule) !=
            archive_finance.boundary(now + timedelta(seconds=2), schedule)) is yields


def test_archiving_pause_survives_both_journal_writes(settings):
    app = application(settings)
    app.scheduled = True
    key = 'backup-finish:daily-example'
    def paused():
        return {'state': 'WAITING', 'reason': 'BACKUP_ARCHIVE_IN_PROGRESS',
                'verification_progress': {'units_this_call': 7, 'slice_elapsed_ms': 10125,
                                          'checkpoint_ms': 23, 'slice_overrun_ms': 2}}

    app._step(key, paused)
    saved = app.journal.get_task(key)
    assert saved['state'] == 'WAITING' and saved['next_retry_at'] is None
    assert saved['result']['verification_progress'] == paused()['verification_progress']
    assert app._step(key, lambda: {'state': 'COMPLETE'})['state'] == 'COMPLETE'


@pytest.mark.parametrize('change', ['none', 'new_market', 'expired', 'missing_plan',
                                    'open_statement', 'report_pending', 'changed_file', 'due_s4',
                                    'full_original', 'damaged_original', 'only_four_reports', 'report_and_missing'])
def test_only_confirmed_current_inputs_allow_archive_continuation(settings, change):
    app = application(settings)
    app.settings.raw['strategy_four'] = {'enabled': True, 'account_id': 'S4'}
    target = NOW[:10]
    guard = {'cursor': {'cutoff': '2026-11-13T11:45:00+08:00'}, 'db': [1], 'wal': None,
             'validator': 'test'}
    previous = deepcopy(guard)
    if change == 'expired':
        previous['cursor']['cutoff'] = '2026-11-13T11:29:59+08:00'
    if change == 'changed_file':
        previous['db'] = [2]
    app.settings.report.parent.mkdir(exist_ok=True, parents=True)
    app.settings.report.write_text('report')
    app.ledger.pending_workflow_backups = lambda: [{'backup_id': 'pending'}]
    app._collection_guard = lambda: guard
    app._schedule = lambda: {'completed_session': DAY, 'planning_target': target}
    app.market = SimpleNamespace(statement_changes=lambda *a, **k: {
        'changes': [('event', 'code', DAY)] if change == 'new_market' else []})
    app.ledger.revision_state = lambda a: {'settled_through': DAY, 'valued_through': DAY,
        'restate_from': DAY if change == 'open_statement' else None,
        'report_pending': change in {'report_pending', 'only_four_reports', 'report_and_missing'}}
    def frozen(account, **kw):
        if account == 'S4' and change in {'full_original', 'damaged_original'}:
            return {'state': 'UNAVAILABLE'}
        if change in {'only_four_reports', 'report_and_missing'}:
            if change == 'report_and_missing' and account == 'S1-LT':
                return {'state': 'ABSENT'}
            return {'state': 'READY', 'plan_id': 'plan-' + account}
        return {'state': 'ABSENT' if change == 'missing_plan' else 'READY'}
    app.ledger.frozen_plan_receipt = frozen
    app.ledger.get_plan_header = lambda *a, **kw: {'plan_id': 'frozen-original'}
    verified = []
    def view(account, plan_id):
        if change == 'damaged_original':
            raise ValueError('integrity check failed')
        verified.append((account, plan_id))
    app.execution._view = view
    app.due_reuse = SimpleNamespace(confirmed_empty=lambda a, _: a != "S4")
    app._due = lambda *a: [DAY] if change == 'due_s4' else []
    accounts = ['S1', 'S1-LT', 'LLM'] if change in {'only_four_reports', 'report_and_missing'} else ['S1']
    assert app._archive_inputs_current(previous, DAY, target, accounts) == (change in {'none', 'full_original', 'only_four_reports'})
    if change == 'full_original':
        assert verified == [('S4', 'frozen-original')]


@pytest.mark.parametrize('advanced', [0, 7])
def test_parent_retry_follows_actual_progress_on_an_older_capture(settings, advanced):
    app = application(settings)
    app.scheduled = True
    app.ledger.capture_workflow_backup = lambda *args: {'state': 'READY'}
    app.ledger.pending_workflow_backups = lambda: [
        {'backup_id': 'older'}, {'backup_id': 'daily-workflow-current'}]
    app._finish_pending_backup = lambda *args: {
        'state': 'WAITING', 'reason': 'BACKUP_ARCHIVE_IN_PROGRESS', 'backup_id': 'older',
        'verification_progress': {'units_this_call': advanced}}
    key = 'backup:' + DAY + ':current'
    result = app._step(key, lambda: app._backup_current_capture('current', [], DAY))
    assert result['backup_id'] == 'daily-workflow-current'
    assert result['state'] == 'WAITING'
    assert (app.journal.get_task(key)['next_retry_at'] is None) == bool(advanced)


def test_archive_rotates_after_actual_progress_across_new_current_and_blocked_oldest(settings):
    app = application(settings)
    rows = [{'backup_id':name, 'created_at': '2026-11-%02dT19:00:00+08:00' % i}
            for i, name in enumerate(('blocked','old','current','new'),1)]
    visits = []
    def finish(row, day):
        name = row['backup_id']
        visits.append(name)
        if name == 'blocked':
            return {'state':'WAITING','reason':'BACKUP_EVIDENCE_CHANGED','backup_id':name}
        return {'state':'WAITING','reason':'BACKUP_ARCHIVE_IN_PROGRESS','backup_id':name,
                'verification_progress':{'units_this_call':1,'units_completed':len(visits)}}
    app._finish_captured_backup = finish
    app.scheduled = True
    app.current_backup_id = 'current'
    app._finish_pending_backup(rows[:3],DAY)
    app.current_backup_id = 'new'
    app._finish_pending_backup(rows,DAY)
    app._finish_pending_backup(rows,DAY)
    assert visits == ['current','blocked','old','new']


def test_sealed_check_and_history_alternate_until_both_finish(settings):
    app = application(settings)
    app.scheduled = True
    key, original = seed(app)
    visits = []
    history = [{'backup_id': 'old', 'created_at': NOW}]
    app.ledger.pending_workflow_backups = lambda: history
    def verify(bid, **kwargs):
        visits.append('verify')
        if visits.count('verify') == 2:
            return {'state': 'READY'}
        return {'state': 'WAITING', 'reason': 'BACKUP_VERIFICATION_BUDGET_EXHAUSTED',
                'verification_progress': {'units_this_call': 1, 'units_completed': 3}}
    def finish(row, day):
        visits.append('old')
        history.clear()
        return {'state': 'COMPLETE', 'backup_id': 'old'}
    app.ledger.verify_backup_step = verify
    app._finish_captured_backup = finish
    assert app._backup(DAY)['state'] == 'WAITING'
    assert app._backup(DAY)['state'] == 'WAITING'
    assert app._backup(DAY)['state'] == 'SKIPPED'
    assert visits == ['verify', 'old', 'verify']
    assert app.journal.get_task(key) == original


def test_legacy_and_future_seal_obligations_survive_restart_and_record_only_real_ready(settings):
    from datetime import timedelta

    from china_stock_sim.scheduler.state import WorkflowJournal

    now = datetime.fromisoformat('2028-01-03T19:00:00+08:00')
    day, target = '2028-01-03', '2028-01-04'
    journal = WorkflowJournal(settings)
    journal.start('first', now=now)
    journal.context('first', now=now, business_session=day, target_session=target)
    versions = [['S1', 1, 2]]
    for name in ('legacy', 'current'):
        journal.evening_delivery(day, target, name, now, versions=versions)
        journal.evening_delivery(day, target, name, now, sealed=True)
    journal.archive_progress('current', now, {'state': 'READY'})
    journal.expect_archive_verification('new', now)
    journal.expect_archive_verification('unsealed', now)
    journal.finish('first', now=now, state='COMPLETE')
    later = now + timedelta(days=2)
    app = WorkflowApplication(settings, clock=lambda: later, test_mode=True)
    app.run_id = 'restart'
    app.journal.start(app.run_id, now=later)
    app.scheduled = app.observing = True
    app.deadline = monotonic() + 300
    app.current_backup_id = 'current'
    calls = []
    def verify(identity, *, budget_seconds):
        assert budget_seconds > 0
        calls.append(identity)
        if identity == 'new' and calls.count('new') == 1:
            return {'state': 'INTEGRITY_ERROR', 'reason': 'BACKUP_ARCHIVE_UNAVAILABLE'}
        return {'state': 'READY', 'backup_id': identity, 'manifest_sha256': 'f' * 64,
                'verification_phase': 'cached'}
    app.ledger = SimpleNamespace(verify_backup_step=verify, pending_workflow_backups=lambda: [{'backup_id':'unsealed'}])
    business = dict(state='COMPLETE', session=day, target_session=target)
    app.evening_finance_pending = True
    historical = app._verify_sealed_deliveries(business)
    assert historical['state'] == 'PARTIAL' and historical['reason'] == 'TARGET_CAPTURE_OBLIGATIONS_PENDING' and not calls
    app.evening_finance_pending = False
    assert app._verify_sealed_deliveries(business)['state'] == 'PARTIAL'
    assert calls == ['legacy','new']
    real = WorkflowJournal(settings)
    legacy = real.read_current()['evenings'][target]['deliveries']['legacy']
    assert legacy['verified_at'] == later.isoformat() and legacy['sealed_at'] == now.isoformat()
    assert legacy['verification_receipt']['run_id'] == 'restart'
    assert real.get_task('backup-verify:new')['state'] == 'FAILED'
    app._verify_sealed_deliveries(business)
    assert calls == ['legacy','new']
    later += timedelta(hours=1)
    assert real.pending_archive_verifications(target, later) == ['unsealed','new']
    app.archive_deadline = app.archive_wall_deadline = None
    assert app._verify_sealed_deliveries(business)['archive_verifications'] == [{'backup_id':'new','state':'READY'}]
    assert real.pending_archive_verifications(target, later) == ['unsealed']
    with pytest.raises(ValueError, match='不匹配'):
        real.record_archive_verification('unsealed', later,
                {'state':'READY','backup_id':'different','manifest_sha256':'f'*64}, 'restart')
    assert real.get_task('backup-verify:unsealed')['state'] == 'WAITING'


def test_sealed_backlog_shares_one_idle_slice_across_captures_and_releases_financial_priority(settings, monkeypatch):
    import china_stock_sim.application.workflow as module

    app = application(settings)
    app.current_backup_id = 'current'
    app.scheduled = app.observing = True
    clock = [100.]
    monkeypatch.setattr(module, 'monotonic', lambda: clock[0])
    app.deadline = 500.
    app.ledger.pending_workflow_backups = lambda: []
    initial = ['first', 'second', 'third', 'fourth', 'fifth']
    for identity in initial:
        app.journal.expect_archive_verification(identity, NOW)
    spent = []
    def verify(identity, *, budget_seconds):
        spent.append((identity, budget_seconds))
        clock[0] += min(40, budget_seconds)
        return {'state': 'READY', 'backup_id': identity, 'manifest_sha256': 'd' * 64}
    app.ledger.verify_backup_step = verify
    partial = {'state':'PARTIAL', 'session':DAY}
    assert app._verify_sealed_deliveries(partial) == partial and not spent
    app.steps.append({'step':'backup-finish:third','state':'COMPLETE'})
    result = app._verify_sealed_deliveries(partial)
    assert result['state'] == 'PARTIAL'
    assert len(spent) == 3 and [seconds for _, seconds in spent] == [117., 77., 37.]
    assert len(app.journal.pending_archive_verifications(None, NOW)) == 2

    # A persisted cold-verifier checkpoint can use the launcher's existing
    # continuation mechanism. A zero-progress attempt still gets a cooldown.
    app.archive_deadline = app.archive_wall_deadline = None
    def paused(identity, *, budget_seconds):
        return {'state': 'WAITING', 'reason': 'BACKUP_VERIFICATION_BUDGET_EXHAUSTED',
                'verification_phase': 'strategy', 'verification_progress': {
                    'units_completed': 27, 'units_this_call': 3 if identity == 'second' else 0}}
    app.ledger.verify_backup_step = paused
    assert app._verify_sealed_deliveries(partial)['state'] == 'PARTIAL'
    assert app.continuation_units == [['backup-verify:second', 27, 'strategy']]
    assert app.journal.pending_archive_verifications(None, NOW) == ['second']
    assert app.journal.get_task('backup-verify:third')['next_retry_at']
    from china_stock_sim.common import validator_sources
    app.ledger.verify_backup_step = lambda identity, **budget: {
        'state': 'WAITING', 'reason': 'BACKUP_VALIDATOR_RELEASE_CHANGED'}
    app.journal.expect_archive_verification('other', NOW)
    result = app._verify_sealed_deliveries(partial)
    assert result['archive_verifications'] == [{'backup_id':'other', 'state':'WAITING'}]
    monkeypatch.setattr(validator_sources, 'release_current', lambda: False)
    assert 'other' not in app.journal.pending_archive_verifications(None, NOW)
    monkeypatch.setattr(validator_sources, 'release_current', lambda: True)
    assert 'other' in app.journal.pending_archive_verifications(None, NOW)
    assert 'third' not in app.journal.pending_archive_verifications(None, NOW)




def test_idle_delivery_expands_local_slice_but_preserves_financial_boundary(settings, monkeypatch):
    import china_stock_sim.application.workflow as module

    monkeypatch.setattr(module, 'monotonic', lambda: 100.)
    app = application(settings)
    app.current_backup_id = 'current'
    app.scheduled = app.observing = True
    app.deadline = 500.
    app.ledger.pending_workflow_backups = lambda: []
    app.journal.expect_archive_verification('historical', NOW)
    budgets = []

    def verify(identity, *, budget_seconds):
        budgets.append(budget_seconds)
        return {'state': 'READY', 'backup_id': identity, 'manifest_sha256': 'd' * 64}

    app.ledger.verify_backup_step = verify
    assert app._backup_budget() == 117.
    app._verify_sealed_deliveries({'state': 'COMPLETE', 'session': DAY})
    assert budgets == [397.]
    app.journal.expect_archive_verification('other', NOW)
    app.planning_deadline = datetime.fromisoformat(NOW) + timedelta(seconds=70)
    app._verify_sealed_deliveries({'state': 'COMPLETE', 'session': DAY})
    assert budgets == [397., 67.]


def test_interrupted_seal_records_earliest_proven_confirmation_without_backdating(settings):
    from datetime import timedelta

    from china_stock_sim.scheduler.state import WorkflowJournal

    journal = WorkflowJournal(settings)
    start = datetime.fromisoformat('2038-01-04T19:00:00+08:00')
    finish = start + timedelta(minutes=1)
    checked = finish + timedelta(days=1)
    day, target = '2038-01-04', '2038-01-05'
    journal.start('initial', now=start)
    journal.context('initial', now=start, business_session=day, target_session=target)
    for name in ('legacy', 'interrupted', 'mismatch'):
        journal.evening_delivery(day, target, name, start, versions=[['S1', 1, 2]])
    journal.expect_archive_verification('interrupted', start)
    for key, identity in [('legacy','legacy'), ('mismatch','other')]:
        journal.save_task('backup-finish:' + key, now=finish, state='COMPLETE',
                          result={'state': 'COMPLETE', 'backup_id': identity})
    assert set(journal.pending_archive_verifications(target, checked)) == {'interrupted','legacy'}
    for name in ('legacy', 'interrupted'):
        journal.record_archive_verification(name, checked,
            {'state':'READY', 'backup_id':name, 'manifest_sha256':'e'*64}, 'later')
    rows = journal.read_current()['evenings'][target]['deliveries']
    assert rows['legacy']['seal_confirmation_source'] == 'FINISH_TASK'
    assert rows['legacy']['seal_confirmed_at'] == finish.isoformat()
    assert rows['interrupted']['seal_confirmation_source'] == 'VERIFICATION_READY'
    assert rows['interrupted']['seal_confirmed_at'] == checked.isoformat()
    for name in ('legacy', 'interrupted'):
        assert not rows[name].get('sealed_at') and rows[name]['verified_at'] == checked.isoformat()
    assert 'verified_at' not in rows['mismatch']


@pytest.mark.parametrize('available_after,expected_visits',[(3,3),(1,1)])
def test_saved_120_second_slice_continues_in_same_run_and_stops_for_new_financial_work(
        settings,monkeypatch,available_after,expected_visits):
    import os

    from china_stock_sim.application import workflow as module
    app=application(settings)
    app.scheduled=app.observing=True
    app.current_backup_id='current'
    clock=[100.]
    monkeypatch.setattr(module,'monotonic',lambda:clock[0])
    app.deadline=900.
    app.journal.expect_archive_verification('current',NOW)
    app.ledger.pending_workflow_backups=lambda:[]
    app._schedule=lambda:dict(completed_session=DAY,planning_target='2026-11-13')
    visits=[]
    app._finance_can_advance=lambda schedule,accounts:len(visits)>=available_after
    def verify(identity,*,budget_seconds):
        visits.append((os.getpid(),app.run_id,identity,budget_seconds))
        clock[0]+=budget_seconds
        return dict(state='WAITING',reason='BACKUP_VERIFICATION_BUDGET_EXHAUSTED',verification_phase='strategy',
                    verification_progress={'units_completed':len(visits),'units_this_call':1,'checkpoint_ms':5})
    app.ledger.verify_backup_step=verify
    result=app._verify_sealed_deliveries(dict(state='COMPLETE',session=DAY,target_session='2026-11-13'))
    assert result['state']=='PARTIAL' and len(visits)==expected_visits
    assert len(set(visits))==1 and visits[0][3]==117
    assert app.journal.get_task('backup-verify:current')['result']['run_id']==app.run_id


@pytest.mark.parametrize('peer_retries,total,mono_elapsed,wall_elapsed,entered', [
    ([55,35],150,2,34,False),    # a second account is due before the 09:00 planning cutoff
    ([55,35],150,2,25,True),     # awake within the peer's remaining financial opportunity
    ([],150,2,66,False),          # sleep passed 09:00 in the verifier's first header replay
    ([],20,24,-40,False),         # invocation ends first, despite a backwards wall clock
])
def test_scheduled_financial_deadlines_survive_replay_and_clock_changes(
        settings, tmp_path, monkeypatch, peer_retries, total, mono_elapsed, wall_elapsed, entered):
    from china_stock_sim.application import workflow as module
    from china_stock_sim.ledger import backup_verification as verifier

    app=application(settings)
    wall_start=datetime.fromisoformat('2026-11-13T08:58:55+08:00')
    ticks=[1000.0,wall_start.timestamp()]
    monkeypatch.setattr(module,'monotonic',lambda:ticks[0])
    monkeypatch.setattr(verifier,'monotonic',lambda:ticks[0])
    monkeypatch.setattr(verifier,'wall_time',lambda:ticks[1])
    app.clock=lambda:datetime.fromtimestamp(ticks[1],wall_start.tzinfo)
    app.scheduled=True
    app.deadline=ticks[0]+total
    app.s4_cutoff=wall_start.replace(hour=9,minute=0,second=0)
    app.steps=[{'state':'WAITING','step':'plan:'+account,
                'next_retry_at':(wall_start+timedelta(seconds=offset)).isoformat()}
               for account,offset in zip(('S1','S1-LT'),peer_retries)]
    visits=[]

    def verify(identity,*,budget_seconds):
        p=verifier.Progress(tmp_path,identity,ticks[0]+budget_seconds,{'root':str(tmp_path)},ticks[0],ticks[1])
        ticks[0]+=mono_elapsed
        ticks[1]+=wall_elapsed
        try:
            p.unit('unknown:first',lambda:visits.append(identity) or True)
        except verifier.Paused:
            pass
        return {'state':'WAITING','reason':'BACKUP_VERIFICATION_BUDGET_EXHAUSTED',
                'verification_progress':p.summary()}

    app.ledger.verify_backup_step=verify
    checked=app._verify_backup('isolated')
    assert checked['verification_progress']['units_this_call']==int(entered)
    assert visits==(['isolated'] if entered else [])


@pytest.mark.parametrize(('kind','state','expect_ready'), [
    ('NO_PLAN', 'MODEL_FAILED', False),
    ('SUPERSEDED_NO_PLAN', 'MODEL_FAILED', True),
    (None, None, True),
    ('NO_PLAN', 'MISSED_CUTOFF', True),
])
def test_archive_financial_priority_uses_live_target_model_terminal(settings, kind, state, expect_ready):
    target = '2026-11-16'
    app = application(settings)
    app.scheduled = True
    app._planning_window = lambda *a: 3600
    app.ledger.get_plan_header = lambda account, **k: None if account == 'LLM' else {'id':'frozen'}
    app.ledger.no_plan_status = lambda a, d: {'kind':kind, 'status':state, 'target_session':d} if kind else None
    app.steps = [{'step':'plan:'+target+':LLM', 'state':'MODEL_FAILED'}]
    schedule = {'planning_target':target,'plan_allowed':True}
    assert app._finance_can_advance(schedule,['S1','LLM']) is expect_ready
    assert app._report_waits_for_plans(schedule,['S1','LLM']) is expect_ready
    app.steps[0]['step'] = 'plan:2026-11-13:LLM'
    assert app._finance_can_advance(schedule,['LLM'])
    app.steps[0]['step'] = 'plan:'+target+':LLM'
    assert app._finance_can_advance(schedule,['LLM','another']) is expect_ready  # another already frozen
    app.ledger.get_plan_header = lambda *a, **k: None
    assert app._finance_can_advance(schedule,['LLM','S1'])


def test_reserved_capture_sets_no_cooldown_or_fake_progress_then_resumes(settings):
    app = application(settings)
    app.scheduled = True
    app.current_backup_id = 'current'
    rows = [{'created_at': NOW, 'backup_id': k} for k in ('older', 'current')]
    app._backup_budget = lambda: 0
    app.ledger.finish_workflow_backup = lambda *a, **k: pytest.fail('A financially reserved slice must not start backup')
    result = app._finish_pending_backup(rows,DAY)
    assert result['reason'] == 'BACKUP_WINDOW_RESERVED'
    assert not app.continuation_units
    attempted=[(r['backup_id'],app.journal.get_task('backup-finish:'+r['backup_id'])) for r in rows]
    assert sum(bool(t) for _,t in attempted) == 1
    assert all(not t or not t.get('next_retry_at') for _,t in attempted)
    app._backup_budget = lambda: 30
    advanced=[]
    def finish(row,day):
        advanced.append(row['backup_id'])
        return {'state':'WAITING','reason':'BACKUP_ARCHIVE_IN_PROGRESS','backup_id':row['backup_id'],
                'verification_progress':{'units_this_call':1,'units_completed':7}}
    app._finish_captured_backup = finish
    result = app._finish_pending_backup(rows, DAY)
    assert advanced and result['verification_progress']['units_completed'] == 7
    assert app.continuation_units


def test_sealed_verify_may_run_during_durably_exhausted_model_wait(settings):
    app=application(settings)
    target='2026-11-16'
    app.steps=[{'step':'plan:'+target+':LLM','state':'MODEL_FAILED'}]
    called=[]
    app.journal.pending_archive_verifications=lambda *args: called.append(args) or []
    app.ledger.no_plan_status=lambda account, day: {'kind':'NO_PLAN','target_session':day,'status':'MODEL_FAILED'}
    business={'state':'PARTIAL','target_session':target}
    assert app._verify_sealed_deliveries(business)==business and len(called)==1
    app.ledger.no_plan_status=lambda account, day: None
    app._verify_sealed_deliveries(business)
    assert len(called)==1
    def busy(account,day): raise OSError('injected read failure')
    app.ledger.no_plan_status=busy
    app._verify_sealed_deliveries(business)
    assert len(called)==1


@pytest.mark.parametrize("case", ["eligible", "cooldown", "history_only", "not_progressing", "finance"])
def test_historical_verification_renews_with_a_turn_for_eligible_target_creation(settings, monkeypatch, case):
    from china_stock_sim.application import workflow as module
    app = application(settings)
    app.scheduled = True
    target = '2026-11-13'
    clock = [100.]
    monkeypatch.setattr(module, "monotonic", lambda: clock[0])
    app.deadline = 1600.
    scope = {"session": DAY, "expected_captures": {"target": {}}, "deliveries": {}}
    app._target_archive_scope = lambda _: {} if case == "history_only" else scope
    app._schedule = lambda: {"completed_session":DAY, "planning_target":target}
    order = []
    app.journal.expect_archive_verification("old", NOW)
    app.ledger.pending_workflow_backups = lambda: [{"backup_id":"target","created_at":NOW}]
    if case == "cooldown":
        app.journal.save_task("backup-finish:target", now=NOW, state="WAITING",
                              next_retry_at=datetime.fromisoformat(NOW)+timedelta(days=1), result={})
    app._finance_can_advance = lambda *_: len([i for i in order if i == 'old']) >= (1 if case == "finance" else 3)
    def verify(identity, *, budget_seconds):
        order.append(identity)
        clock[0] += 100
        return {"state":"WAITING","reason":"BACKUP_VERIFICATION_BUDGET_EXHAUSTED",
                "verification_progress":{"units_completed":order.count(identity),"units_this_call":1,"checkpoint_ms":10}}
    app.ledger.verify_backup_step = verify
    def write(rows,day, *, rotate_target):
        assert rotate_target
        assert day == DAY and [r["backup_id"] for r in rows] == ["target"]
        order.append("target")
        clock[0] += 20
        return {"state":"WAITING", "advanced": case != "not_progressing"}
    app._finish_pending_backup = write
    result = app._verify_sealed_deliveries({"state":"COMPLETE","session":DAY,"target_session":target})
    assert result["state"] == "PARTIAL"
    assert order == {"eligible":["old","target","old","target","old"],
                     "not_progressing":["old","target","old","old"],"cooldown":["old"]*3,
                     "history_only":["old"]*3,"finance":["old"]}[case]


def test_target_verification_debt_remains_waiting_during_cooldown(settings):
    app = application(settings)
    target = "2026-11-13"
    scope = {"session":DAY, "expected_captures":{"item":{}}, "deliveries":{"item":{"sealed_at":NOW}}}
    app._target_archive_scope = lambda _: scope
    app.journal.pending_archive_verifications = lambda *_: []
    result = app._verify_sealed_deliveries({"state":"COMPLETE","session":DAY,"target_session":target})
    assert result["state"] == "PARTIAL" and result["pending_archive_count"] == 1


def test_required_real_end_replaces_only_the_unclosed_owner_of_this_target(settings):
    from china_stock_sim.application.workflow import compact
    from china_stock_sim.scheduler.state import WorkflowJournal

    journal = WorkflowJournal(settings)
    day, target = '2038-01-04','2038-01-05'
    start = datetime.fromisoformat(day+'T19:00:00+08:00')
    def round_at(name, n, outcome, required=False):
        at = start+timedelta(minutes=n)
        journal.start(name, now=at, metadata={'invocation':[day, format(n,'032x')]})
        journal.context(name, now=at, business_session=day, target_session=target)
        summary = compact({'session':day,'target_session':target,'state':outcome,'target_close_required':required})
        summary['run_outcome']=outcome
        journal.finish(name, now=at+timedelta(seconds=1), state='COMPLETE' if outcome=='COMPLETE' else 'PARTIAL',
                       result=summary)
        return journal.read_current()['evenings'][target]['last_necessary_run']['run_id']
    assert round_at('previous',1,'COMPLETE') == 'previous'
    assert round_at('when_history_waits',2,'WAITING') == 'previous'
    assert round_at('verified_target_without_real_end',3,'COMPLETE',True) == 'verified_target_without_real_end'
    assert round_at('background_after_normal_end',4,'WAITING') == 'verified_target_without_real_end'


def test_target_capture_rotation_resumes_from_persisted_attempt_order(settings):
    app=application(settings)
    app.current_backup_id='this'
    candidates=[{'backup_id':n,'created_at':NOW} for n in ('this','first','second','third')]
    base=datetime.fromisoformat(NOW)
    for n,name in enumerate(('first','second')):
        app.journal.save_task('backup-finish:'+name,now=base+timedelta(seconds=n),state='WAITING',
                              result={'state':'WAITING','advanced':True})
    app.journal.save_task('archive-turn',now=base+timedelta(seconds=2),state='COMPLETE',
                          result={'was_current':True})
    app.journal.finish(app.run_id,now=base+timedelta(seconds=3),state='PARTIAL')
    app.run_id='later'
    app.clock=lambda:base+timedelta(seconds=4)
    app.journal.start(app.run_id,now=app._now())
    visits=[]
    app._finish_captured_backup=lambda row,day: visits.append(row['backup_id']) or {'state':'WAITING','advanced':True,'backup_id':row['backup_id']}
    result=app._finish_pending_backup(candidates,DAY,rotate_target=True)
    assert visits==['third'] and result['advanced']


def test_each_terminal_historical_verification_gives_the_current_queue_a_turn(settings, monkeypatch):
    from china_stock_sim.application import workflow as module
    app = application(settings)
    app.scheduled = True
    target = '2026-11-13'
    clock = [100.]
    monkeypatch.setattr(module, "monotonic", lambda: clock[0])
    app.deadline = 1600.
    scope = {"session": DAY, "expected_captures": {"current":{}}, "deliveries": {}}
    app._target_archive_scope = lambda _: scope
    app._schedule = lambda: {"completed_session":DAY,"planning_target":target}
    app._finance_can_advance = lambda *_: False
    app.ledger.pending_workflow_backups = lambda: [{"backup_id":"current","created_at":NOW}]
    app.journal.pending_archive_verifications = lambda *_: ["older1","older2","older3"]
    visits = []
    def verify(identity,**_):
        visits.append(identity)
        return {"state":"READY"}
    def create(rows, day, *, rotate_target):
        visits.append(rows[0]["backup_id"])
        return {"state":"WAITING","advanced":True}
    app._verify_backup = verify
    app._finish_pending_backup = create
    outcome = app._verify_sealed_deliveries({"state":"COMPLETE","session":DAY,"target_session":target})
    assert visits == ["older1","current","older2","current","older3","current"]
    assert outcome["state"] == "PARTIAL" and outcome["pending_archive_count"] == 1


@pytest.mark.parametrize("damage", ["new_capture", "wrong_target"])
def test_close_witness_uses_exact_scope_not_another_target_or_changed_revision(settings, damage):
    from china_stock_sim.scheduler.state import WorkflowJournal, capture_generation

    journal = WorkflowJournal(settings)
    day = '2038-01-04'
    target, other = '2038-01-05', '2038-01-06'
    at = datetime.fromisoformat(day+'T19:00:00+08:00')
    versions = [['A',1,2],['B',2,3],['C',3,4],['D',4,5]]
    key = 'archive'
    for name in (target,other):
        journal.start(name, now=at, metadata={'invocation':[day,'b'*32]})
        journal.context(name, now=at, business_session=day, target_session=name)
        journal.expect_evening_capture(day,name,key,versions,at)
        journal.evening_delivery(day,name,key,at,versions=versions)
        journal.evening_delivery(day,name,key,at,sealed=True)
        journal.finish(name,now=at,state='PARTIAL')
    journal.start('closing',now=at,metadata={'invocation':[day,'a'*32]})
    journal.context('closing',now=at,business_session=day,target_session=target)
    journal.record_archive_verification(key,at,{'state':'READY','backup_id':key,
            'manifest_sha256':'a'*64,'verification_rules_digest':'rules'},'closing')
    scopes=journal.read_current()['evenings']
    assert all(scopes[n]['deliveries'][key]['verification_receipt']['backup_id']==key for n in (target,other))
    witness={'session':day,'target_session':other if damage=='wrong_target' else target,
             'verified_capture_id':key,'capture_generation':capture_generation(scopes[target],key),
             'delivery_generation':'d'*64}
    out={'state':'COMPLETE','session':day,'target_session':target,'run_outcome':'COMPLETE',
         'target_close_required':True,'target_close_witness':witness}
    if damage=='new_capture':
        journal.expect_evening_capture(day,target,'late',[[n,a,r+1] for n,a,r in versions],at)
    finished=journal.finish('closing',now=at,state='COMPLETE',result=out)
    assert finished['state']=='PARTIAL' and finished['result']['reason']=='TARGET_CLOSE_EVIDENCE_CHANGED'
    scopes=journal.read_current()['evenings']
    assert not scopes[target].get('last_necessary_run') and not scopes[other].get('last_necessary_run')


def test_changed_rules_prioritize_final_and_recheck_each_current_intermediate(settings):
    from china_stock_sim.common.policies import policy_digest
    from china_stock_sim.common.validator_sources import sealed_rules
    from china_stock_sim.scheduler.state import WorkflowJournal, capture_generation

    journal = WorkflowJournal(settings)
    old_day, day, target = '2038-01-03', '2038-01-04', '2038-01-05'
    start = datetime.fromisoformat(old_day + 'T19:00:00+08:00')
    at = start + timedelta(days=1)
    rules = policy_digest(sealed_rules())

    def declare(run, day, target, identities, now):
        journal.start(run, now=now)
        journal.context(run, now=now, business_session=day, target_session=target)
        for key, revision in identities:
            versions = [[n, revision, revision] for n in ('A', 'B', 'C', 'D')]
            journal.expect_evening_capture(day, target, key, versions, now)
            journal.evening_delivery(day, target, key, now, versions=versions)
            journal.evening_delivery(day, target, key, now, sealed=True)
            journal.expect_archive_verification(key, now)
            if key != 'outstanding':
                journal.record_archive_verification(key, now, proof(key, 'old'), run)
    def proof(key, version):
        return {'state': 'READY', 'backup_id': key, 'manifest_sha256': 'f'*64, 'verification_rules_digest': version}
    def scope(target):
        return journal.read_current()['evenings'][target]

    declare('previous', old_day, day, [('shared', 1), ('only_old', 6)], start)
    journal.finish('previous', now=start, state='COMPLETE')
    history = scope(day)['deliveries']
    declare('r', day, target, [('shared', 1), ('middle', 2), ('outstanding', 3), ('final', 4)], at)
    queued = journal.pending_archive_verifications(target, at)
    assert queued[0] == 'final' and set(queued) == {'shared', 'middle', 'outstanding', 'final'}
    assert journal.get_task('backup-verify:middle')['state'] == 'COMPLETE'
    journal.record_archive_verification('final', at, proof('final', rules), 'r')
    generation = capture_generation(scope(target), 'final')
    prior = scope(target)['deliveries']['middle']['verification_receipt']
    later = at + timedelta(minutes=5)
    journal.record_archive_verification('middle', at, {'state': 'WAITING', 'reason': 'BACKUP_VERIFICATION_BUDGET_EXHAUSTED'},
                                        'r', next_retry_at=later)
    assert journal.get_task('backup-verify:middle')['state'] == 'WAITING'
    assert scope(target)['deliveries']['middle']['verification_receipt'] == prior
    assert set(journal.pending_archive_verifications(target, at)) == {'outstanding', 'shared'}
    assert set(journal.pending_archive_verifications(target, later)) == {'outstanding', 'shared', 'middle'}
    for key in ('shared', 'middle', 'outstanding'):
        journal.record_archive_verification(key, later, proof(key, rules), 'r')
        assert journal.get_task('backup-verify:' + key)['state'] == 'COMPLETE'
        assert capture_generation(scope(target), 'final') == generation
    assert not journal.pending_archive_verifications(target, later)
    assert scope(day)['deliveries'] == history
    updated = scope(target)['deliveries']['middle']
    assert updated['verified_at'] == at.isoformat()
    assert updated['verification_receipt']['checked_at'] == later.isoformat()
    assert updated['verification_receipt']['verification_rules_digest'] == rules


def test_dispatched_recheck_crosses_evening_without_changing_original_receipt_or_end(settings, monkeypatch):
    import json

    from china_stock_sim.application.workflow_delivery_evidence import necessary_run_end
    from china_stock_sim.common.validator_sources import sealed_rules
    from china_stock_sim.runtime import recording
    from china_stock_sim.scheduler.state import WorkflowJournal

    day, first, second = '2038-01-04', '2038-01-05', '2038-01-06'
    now = [datetime.fromisoformat(day + 'T19:00:00+08:00')]
    monkeypatch.setattr(recording, '_now', lambda: now[0].isoformat())
    rules = policy_digest(sealed_rules())
    journal = WorkflowJournal(settings)
    old_run = 'a' * 32

    def begin(identity, day, target):
        journal.start(identity, now=now[0], metadata={'invocation': recording.invocation_location()})
        journal.context(identity, now=now[0], business_session=day, target_session=target)

    def proof(key, version):
        return {'state': 'READY', 'backup_id': key, 'manifest_sha256': 'a'*64, 'verification_rules_digest': version}

    def old_workflow():
        begin(old_run, day, first)
        for i, key in enumerate(('intermediate', 'unopened', 'final')):
            versions = [[a, i, i] for a in ('A', 'B', 'C', 'D')]
            journal.expect_evening_capture(day, first, key, versions, now[0])
            journal.evening_delivery(day, first, key, now[0], versions=versions)
            journal.evening_delivery(day, first, key, now[0], sealed=True)
            journal.record_archive_verification(key, now[0], proof(key, 'old' if key != 'final' else rules), old_run)
        result = {'state': 'COMPLETE', 'run_outcome': 'COMPLETE', 'run_id': old_run, 'session': day, 'target_session': first}
        journal.finish(old_run, now=now[0], state='COMPLETE', result=result)
        return result, 0

    recording.run_observed(settings.root, 'workflow', old_workflow, scheduled=True)
    owner = journal.read_current()['evenings'][first]['last_necessary_run']
    assert necessary_run_end(settings.root, owner) == now[0].isoformat()
    end_path = settings.root / 'logs/runtime' / owner['invocation'][0] / (owner['invocation'][1] + '.jsonl')
    original_end = end_path.read_bytes()
    old_receipt = journal.read_current()['evenings'][first]['deliveries']['intermediate']['verification_receipt']
    wait = {'state': 'WAITING', 'reason': 'BACKUP_VERIFICATION_BUDGET_EXHAUSTED', 'verification_phase': 'members'}
    begin('old-recheck', day, first)
    journal.record_archive_verification('intermediate', now[0], wait, 'old-recheck')
    journal.finish('old-recheck', now=now[0], state='PARTIAL')
    original_scope = json.dumps(journal.read_current()['evenings'][first], sort_keys=True)
    now[0] += timedelta(days=1)
    app = WorkflowApplication(settings, clock=lambda: now[0], test_mode=True)
    app.run_id, app.steps, app.continuation_units = 'new-recheck', [], []
    app.scheduled = app.observing = True
    app.deadline = monotonic() + 300
    app._round_scopes = set()
    app._remaining = app._backup_budget = lambda **kwargs: 120
    checks = []

    def next_unit(key, *, budget_seconds):
        assert key == 'intermediate'
        checks.append(key)
        return wait if len(checks) == 1 else proof(key, rules)

    app.ledger = SimpleNamespace(verify_backup_step=next_unit, pending_workflow_backups=lambda: [])
    begin(app.run_id, first, second)
    business = {'state': 'COMPLETE', 'session': first, 'target_session': second}
    assert journal.pending_archive_verifications(second, now[0]) == ['intermediate']
    assert app._run_archive_verifications(business)['archive_verifications'] == [{'backup_id':'intermediate','state':'WAITING'}]
    task = journal.get_task('backup-verify:intermediate')
    assert task['state'] == 'WAITING' and task['result']['recheck_target'] == first
    assert journal.pending_archive_verifications(second, now[0]) == []
    now[0] = datetime.fromisoformat(task['next_retry_at'])
    assert journal.pending_archive_verifications(second, now[0]) == ['intermediate']
    journal.record_archive_verification('intermediate', now[0], proof('intermediate', 'stale'), app.run_id)
    assert journal.get_task('backup-verify:intermediate') == task
    out = app._run_archive_verifications(business)
    assert out['archive_verifications'] == [{'backup_id':'intermediate','state':'READY'}]
    assert journal.get_task('backup-verify:intermediate')['result']['verification_rules_digest'] == rules
    assert journal.pending_archive_verifications(second, now[0]) == []
    assert checks == ['intermediate', 'intermediate']
    assert json.dumps(journal.read_current()['evenings'][first], sort_keys=True) == original_scope
    assert journal.read_current()['evenings'][first]['deliveries']['intermediate']['verification_receipt'] == old_receipt
    assert end_path.read_bytes() == original_end and necessary_run_end(settings.root, owner)


@pytest.mark.parametrize('finance_wakes,expected_reserve', [(False, 3), (True, None)])
def test_reserve_applies_only_to_an_archive_only_continuation(settings, monkeypatch, finance_wakes, expected_reserve):
    from china_stock_sim.application import workflow as module

    app = application(settings)
    app.scheduled = True
    target = '2026-11-13'
    clock = [100.0]
    monkeypatch.setattr(module, 'monotonic', lambda: clock[0])
    app.deadline = 700
    app._target_archive_scope = lambda _: {'session': DAY, 'expected_captures': {'current': {}}, 'deliveries': {}}
    app._schedule = lambda: {'completed_session': DAY, 'planning_target': target}
    app.ledger.pending_workflow_backups = lambda: []
    app.journal.pending_archive_verifications = lambda *_: ['old']
    checks = []
    app._finance_can_advance = lambda *_: finance_wakes and bool(checks)

    def verify(identity, **kwargs):
        checks.append(identity)
        clock[0] = 300 if finance_wakes else 699
        return {'state': 'WAITING', 'reason': 'BACKUP_VERIFICATION_BUDGET_EXHAUSTED',
                'verification_progress': {'units_completed': 13985, 'units_this_call': 1372, 'checkpoint_ms': 934}}

    app._verify_backup = verify
    result = app._run_archive_verifications({'state': 'COMPLETE', 'session': DAY, 'target_session': target})
    assert checks == ['old']
    assert result.get('archive_continuation_reserve') == expected_reserve
    assert result['reason'] == 'ARCHIVE_DELIVERY_VERIFICATION_PENDING'
    assert app.journal.get_task('backup-verify:old')['state'] == 'WAITING'
    assert app.continuation_units == [['backup-verify:old', 13985, None]]


@pytest.mark.parametrize('stop', ['complete', 'financial', 'blocked', 'deadline', 'recheck-finance'])
def test_registered_seals_and_final_proof_precede_discretionary_same_target_checks(settings, monkeypatch, stop):
    from china_stock_sim.application import workflow as module
    from china_stock_sim.common.validator_sources import sealed_rules

    app = application(settings)
    app.scheduled = True
    target = '2026-11-13'
    clock = [100.0]
    monkeypatch.setattr(module, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(module, 'workflow_end_recordable', lambda *_: True)
    app.deadline, app.current_backup_id = 1900, 'final'
    identities = ['first', 'second', 'final']
    vectors = {key: [[a, n, 2*n] for a in ('LLM', 'S1', 'S1-LT', 'S4')]
               for n, key in enumerate(identities, 1)}
    scope = {'session': DAY, 'expected_captures': {key: {'versions': v} for key, v in vectors.items()},
             'deliveries': {key: {'versions': v} for key,v in vectors.items()}}
    for key in ('first','second'):
        scope['deliveries'][key]['sealed_at'] = NOW
    app._target_archive_scope = lambda *_: scope
    app._schedule = lambda: {'completed_session': DAY, 'planning_target': target}
    events = []
    app._finance_can_advance = lambda *_: stop == 'financial' and len(events) == 1
    app.ledger.pending_workflow_backups = lambda: ([] if 'sealed_at' in scope['deliveries']['final']
                                                   else [{'backup_id':'final', 'created_at': NOW}])
    app.journal.pending_archive_verifications = lambda *_: [*['first', 'second'],
        *(['final'] if 'sealed_at' in scope['deliveries']['final'] and 'verification_receipt' not in scope['deliveries']['final'] else [])]
    def finish(row, day):
        assert row['backup_id'] == 'final'
        events.append('seal:'+row['backup_id'])
        n = len(events)
        clock[0] += 5.0
        if stop == 'blocked':
            return {'state':'WAITING', 'reason':'CAPTURED_BACKUP_UNAVAILABLE', 'backup_id':'final'}
        if stop == 'deadline':
            clock[0] = app.deadline
        if n == 3:
            scope['deliveries']['final']['sealed_at'] = NOW
            return {'state':'COMPLETE', 'backup_id':'final'}
        return {'state':'WAITING','reason':'BACKUP_ARCHIVE_IN_PROGRESS','backup_id':'final',
                'verification_progress':{'phase':'inventory','units_completed':10*n,'units_this_call':10}}
    app._finish_captured_backup = finish
    def verify(identity):
        events.append('verify:'+identity)
        if identity=='final' and events.count('verify:final') < 2:
            return {'state':'WAITING','reason':'BACKUP_VERIFICATION_BUDGET_EXHAUSTED',
                    'verification_progress':{'phase':'strategy','units_completed':13,'units_this_call':3,'checkpoint_ms':5}}
        receipt = {'state':'READY', 'backup_id':identity, 'manifest_sha256':'f'*64,
                   'verification_rules_digest':policy_digest(sealed_rules()), 'checked_at':NOW}
        scope['deliveries'][identity]['verification_receipt'] = receipt
        return receipt
    app._verify_backup = verify
    app._target_close = lambda business, scope: (
        {'state':'NEEDS_END', 'witness':{'verified_capture_id':'final'}}
        if business.get('state') == 'COMPLETE' and not app._pending_target_archives(scope)
        else {'state':'PENDING'})
    business = {'session':DAY,'target_session':target,'state':'PARTIAL' if stop=='recheck-finance' else 'COMPLETE',
                'reason':'ARCHIVE_INPUTS_CURRENT'}
    result=app._verify_sealed_deliveries(business)
    if stop == 'blocked':
        assert events == ['seal:final','verify:first','verify:second']
        assert result.get('target_close_required') is None
    elif stop in ('deadline','financial'):
        assert events == ['seal:final'] and not result.get('target_close_required')
    else:
        assert events == ['seal:final']*3 + ['verify:final']*2
        if stop == 'recheck-finance':
            assert result['state'] == 'PARTIAL' and app.continuation_units[-1][0] == 'target-archive-complete'
        else:
            assert result.get('target_close_required') and result['target_close_witness']['verified_capture_id'] == 'final'
            # The next invocation with a real END keeps the two prior revisions independently eligible.
            app._target_close = lambda *_: {'state':'WITNESSED'}
            result = app._verify_sealed_deliveries(business)
            assert result['state'] == 'COMPLETE' and events[-2:] == ['verify:first','verify:second']


@pytest.mark.parametrize('wall_shift', [90*60, -60])
def test_scheduled_invocation_hard_wall_applies_at_each_workflow_dispatch(settings, monkeypatch, wall_shift):
    from china_stock_sim.application import workflow as module
    from china_stock_sim.application.workflow_strategy_four import _budget as disclosure_budget

    app = application(settings)
    app.scheduled = True
    tick = [100.0]
    wall = [datetime.fromisoformat('2026-12-04T05:45:00+08:00')]
    monkeypatch.setattr(module, 'monotonic', lambda: tick[0])
    app.clock = lambda: wall[0]
    app.deadline, app.delivery_slice_seconds = 1900, 300
    app.invocation_started_at = wall[0] - timedelta(minutes=30)
    app.invocation_ends_at = wall[0] + timedelta(minutes=30)
    assert app._backup_budget() == 297
    assert app.archive_wall_deadline == app.invocation_ends_at
    assert app._data_budget() > 0 and disclosure_budget(app) > 0
    committed = []
    def admitted():
        committed.append('started')
        tick[0] += 10
        if wall_shift > 0:
            wall[0] += timedelta(seconds=wall_shift)
        committed.append('checkpoint')
        return {'state':'COMPLETE'}
    assert app._step('admitted', admitted)['state'] == 'COMPLETE'
    if wall_shift < 0:
        wall[0] += timedelta(seconds=wall_shift)
    app.archive_slice_deadline = tick[0] + 300
    assert app._backup_budget() == app._data_budget() == disclosure_budget(app) == 0
    assert app._step('new-work', lambda: pytest.fail('dispatched past the hard wall'))['reason'] == 'RUN_BUDGET_EXHAUSTED'
    # Neither a subrun restoring its old deadline nor a wall correction revives this physical grant.
    app.deadline = 1900
    wall[0] = app.invocation_started_at + timedelta(minutes=40)
    assert app._remaining() == 0
    assert committed == ['started', 'checkpoint']
    assert app.journal.get_task('admitted')['state'] == 'COMPLETE' and app.journal.get_task('new-work') is None


def test_scheduled_context_registers_all_old_rule_positives_before_any_verifier_runs(settings, monkeypatch):
    from china_stock_sim.common.validator_sources import sealed_rules
    from china_stock_sim.scheduler.state import WorkflowJournal

    day, target, following = "2038-01-04", "2038-01-05", "2038-01-06"
    at = datetime.fromisoformat(day + "T19:00:00+08:00")
    journal = WorkflowJournal(settings)
    rules = policy_digest(sealed_rules())
    ids = ["first", "middle", "last"]
    def begin(identity, day, target, when, scheduled):
        journal.start(identity, now=when, metadata={"scheduled": scheduled})
        journal.context(identity, now=when, business_session=day, target_session=target)
    def receipt(key, rule):
        return {"backup_id": key, "state": "READY", "manifest_sha256": policy_digest(key),
                "verification_rules_digest": rule}
    begin("original", day, target, at, False)
    for i, key in enumerate(["unsealed", *ids]):
        versions = [[a, i, i] for a in ("S1", "S1-LT", "S4", "LLM")]
        journal.expect_evening_capture(day, target, key, versions, at)
        journal.evening_delivery(day, target, key, at, versions=versions)
        if key == "unsealed":
            continue
        journal.evening_delivery(day, target, key, at, sealed=True)
        journal.record_archive_verification(key, at, receipt(key, "old"), "original")
    journal.finish("original", now=at, state="COMPLETE")
    at += timedelta(minutes=1)
    original_evening = journal.read_current()["evenings"][target]
    # Seeing the read-only queue (even repeatedly), or running an ordinary/manual writer,
    # never registers anything. A previous history of successful verification is retained.
    before = journal.path.read_bytes()
    assert set(journal.pending_archive_verifications(target, at)) == set(ids)
    assert journal.pending_archive_verifications(following, at) == []
    assert journal.path.read_bytes() == before
    begin("manual", day, target, at, False)
    assert all(journal.get_task("backup-verify:" + k)["state"] == "COMPLETE" for k in ids)
    journal.finish("manual", now=at, state="COMPLETE")
    # D/N still applies after the target's 09:00 trading cutoff and before its 18:10 change.
    at = datetime.fromisoformat(target + "T10:01:00+08:00")
    journal.start("dispatch", now=at, metadata={"scheduled": True})
    original_write = journal._write
    def interrupt(_value):
        raise OSError("isolated crash before atomic write")
    with monkeypatch.context() as patch:
        patch.setattr(journal, "_write", interrupt)
        with pytest.raises(OSError):
            journal.context("dispatch", now=at, business_session=day, target_session=target)
    assert all(journal.get_task("backup-verify:" + k)["state"] == "COMPLETE" for k in ids)
    writes = []
    def record_write(value):
        writes.append(1)
        return original_write(value)
    with monkeypatch.context() as patch:
        patch.setattr(journal, "_write", record_write)
        for _ in range(2):
            journal.context("dispatch", now=at, business_session=day, target_session=target)
    assert writes == [1]
    assert journal.pending_archive_verifications(target, at)[0] == "last"
    assert journal.get_task("backup-verify:unsealed") is None
    assert journal.read_current()["evenings"][target] == original_evening
    assert set(journal.pending_archive_verifications(following, at)) == set(ids)
    original_counts = {k: len(journal.get_task("backup-verify:" + k)["history"]) for k in ids}
    journal.finish("dispatch", now=at, state="COMPLETE")
    at += timedelta(minutes=1)
    begin("restarted", day, target, at, True)
    assert {k: len(journal.get_task("backup-verify:" + k)["history"]) for k in ids} == original_counts
    expires = datetime.fromisoformat(target + "T18:35:00+08:00")
    journal.record_archive_verification("middle", at, {"state": "WAITING", "reason": "BACKUP_RECHECK_REQUIRED"},
                                        "restarted", next_retry_at=expires)
    journal.finish("restarted", now=at, state="COMPLETE")
    before_rollover = journal.read_current()["evenings"][target]
    assert before_rollover["deliveries"]["middle"]["verification_receipt"] == original_evening["deliveries"]["middle"]["verification_receipt"]
    at = datetime.fromisoformat(target + "T18:11:00+08:00")
    begin("next", target, following, at, True)
    assert set(journal.pending_archive_verifications(following, at)) == {"first", "last"}
    with pytest.raises(ValueError, match="清单"):
        journal.record_archive_verification("first", at, {**receipt("first", rules), "manifest_sha256": "a" * 64}, "next")
    assert journal.get_task("backup-verify:first")["state"] == "WAITING"
    for key in ["last", "first"]:
        journal.record_archive_verification(key, at, receipt(key, rules), "next")
    assert journal.pending_archive_verifications(following, at) == []
    assert journal.pending_archive_verifications(following, expires) == ["middle"]
    journal.record_archive_verification("middle", expires, receipt("middle", rules), "next")
    assert journal.pending_archive_verifications(following, expires) == []
    assert journal.read_current()["evenings"][target] == before_rollover
    assert all(journal.get_task("backup-verify:" + k)["result"]["verification_rules_digest"] == rules for k in ids)


@pytest.mark.parametrize('route,verdict,with_progress', [
    ('completed_creation', 'WAITING', True), ('completed_creation', 'READY', True),
    ('completed_creation', 'WAITING', False), ('existing_capture', 'WAITING', True),
    ('existing_capture', 'READY', True), ('existing_capture', 'WAITING', False),
    ('existing_capture', 'INTEGRITY_ERROR', True),
])
def test_verify_existing_capture_emits_one_redacted_slice(settings, route, verdict, with_progress):
    import json

    from china_stock_sim.runtime import recording

    app = application(settings)
    identifier = 'verified-target'
    if route == 'completed_creation':
        _, previous = seed(app)
        backup_id = previous['result']['backup_id']
        def run():
            return app._backup(DAY)
    else:
        backup_id = 'daily-workflow-' + identifier
        app.ledger.capture_workflow_backup = lambda *args: {'state': 'READY'}
        app.ledger.pending_workflow_backups = lambda: []
        def run():
            return app._backup_current_capture(identifier, [], DAY)

    calls = []
    def verify(identity, *, budget_seconds):
        calls.append(identity)
        result = {'state': verdict, 'backup_id': identity}
        if with_progress:
            result.update(verification_phase='strategy', verification_progress={
                'operation': 'independent_verify', 'units_completed': 13444, 'units_this_call': 10,
                'units_reused': 13434, 'units_invalidated': 0, 'resumed': True,
                'unit_active_ms': {'original': 585542}, 'private_sample': 'DO_NOT_PUBLISH'})
        return result

    app.ledger.verify_backup_step = verify
    result, _ = recording.run_observed(settings.root, 'workflow', lambda: (run(), 0))
    assert calls == [backup_id]
    expected = verdict
    if verdict == 'READY':
        expected = 'SKIPPED' if route == 'completed_creation' else 'COMPLETE'
    assert result['state'] == expected
    [path] = settings.root.glob('logs/runtime/*/*.jsonl')
    raw = path.read_text()
    assert 'DO_NOT_PUBLISH' not in raw
    progress = [r for line in raw.splitlines() if (r := json.loads(line)).get('kind') == 'backup.delivery_progress']
    if not with_progress:
        assert progress == []
        return
    [event] = progress
    assert (event['run_id'], event['backup_id']) == (app.run_id, backup_id)
    assert event['verification_progress'] == {
        'phase': 'strategy', 'operation': 'independent_verify', 'units_completed': 13444, 'units_this_call': 10,
        'units_reused': 13434, 'units_invalidated': 0, 'resumed': True, 'unit_active_ms': {'original': 585542}}


@pytest.mark.parametrize('case,expected', [
    ('same_tail', []), ('other_ready', ['second-capture']), ('finance_due', []),
    ('sufficient', ['daily-original']), ('renewed_slice', ['daily-original']),
    ('borrowable_unit', ['daily-original']), ('uncertain_replay', ['daily-original']),
    ('restart', ['daily-original']), ('new_cursor', ['daily-original']), ('new_manifest', ['daily-original']),
    ('missing_cursor', ['daily-original']), ('slow_previous_but_commit_fits', ['daily-original']),
])
def test_same_sealed_cursor_yields_only_its_spent_slice(settings, monkeypatch, case, expected):
    import hashlib
    import json

    from china_stock_sim.application import workflow as module
    from china_stock_sim.ledger import backup_verification as verifier
    from china_stock_sim.runtime import recording

    tick = [1000.0]
    monkeypatch.setattr(module, 'monotonic', lambda: tick[0])
    app = application(settings)
    app.scheduled = True
    app.deadline = 3000
    app.archive_deadline = 2800
    app.archive_slice_deadline = 1600
    app.ledger.pending_workflow_backups = lambda: []
    seed(app)
    bid = 'daily-original'
    app.journal.expect_archive_verification(bid, NOW)
    if case == 'other_ready':
        app.journal.expect_archive_verification('second-capture', NOW)
    path = verifier._progress_path(settings.root, bid)
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest = settings.root / 'data/backups/ledger' / bid / 'manifest.json'
    manifest.parent.mkdir(parents=True)
    manifest.write_bytes(b'sealed test manifest')
    raw = b'same writer checkpoint'
    next_unit = 150000 if case == 'borrowable_unit' else 16424
    active = {'original': 199579, 'binding': 391722}
    if case == 'uncertain_replay':
        active = {}
    progress = {'operation': 'independent_verify', 'required_unit_ms': next_unit, 'checkpoint_ms': 1239,
                'slice_elapsed_ms': 595345, 'units_this_call': 59, 'units_reused': 13444, 'units_completed': 13503,
                'unit_active_ms': active, 'checkpoint_root_bytes': len(raw),
                'checkpoint_digest': hashlib.sha256(raw).hexdigest()}
    calls = []
    def verify(identity, *, budget_seconds):
        calls.append((identity, budget_seconds, verifier._FIRST_UNIT_WINDOW.get()))
        if len(calls) == 1:
            tick[0] = {'sufficient': 1572, 'slow_previous_but_commit_fits': 1595}.get(case, 1596.098)
            path.write_bytes(raw)
            return {'state': 'WAITING', 'reason': 'BACKUP_VERIFICATION_BUDGET_EXHAUSTED', 'backup_id': bid,
                    'budget_exhausted': True, 'verification_phase': 'strategy', 'verification_progress': progress}
        return {'state': 'READY', 'backup_id': identity, 'manifest_sha256': 'd' * 64}

    app.ledger.verify_backup_step = verify
    def run():
        assert app._backup(DAY)['state'] == 'WAITING'
        if case == 'finance_due':
            app.evening_finance_pending = True
        elif case == 'renewed_slice':
            app.archive_slice_deadline += 0.1
        elif case == 'restart':
            app._primary_archive_pause = None
        elif case == 'new_cursor':
            path.write_bytes(raw[:-1] + b'X')
        elif case == 'new_manifest':
            manifest.write_bytes(b'modified test manifest')
        elif case == 'missing_cursor':
            path.unlink()
        result = app._run_archive_verifications({'state': 'PARTIAL', 'reason': 'ARCHIVE_INPUTS_CURRENT', 'session': DAY})
        return result, 0

    recording.run_observed(settings.root, 'workflow', run)
    assert [c[0] for c in calls[1:]] == expected
    if case == 'borrowable_unit':
        _, grant, window = calls[-1]
        assert grant == pytest.approx(.902)
        assert window[0] < next_unit / 1000 < window[1] - tick[0]
    [log] = settings.root.glob('logs/runtime/*/*.jsonl')
    markers = [row for line in log.read_text().splitlines() if
               (row := json.loads(line)).get('stage') == 'backup.checkpoint_handoff' and row['event'] == 'STAGE_END']
    assert [row['backup_id'] for row in markers] == ([bid] if case in {'same_tail', 'other_ready'} else [])
    if markers:
        assert markers[0]['result']['reason'] == 'CURRENT_SLICE_CHECKPOINTED'
        assert app.journal.get_task('backup-verify:' + bid)['next_retry_at'] is None


def test_idle_share_and_short_tail_defer_without_cooldown(settings, monkeypatch):
    from china_stock_sim.application import workflow
    assert [workflow.idle_delivery_seconds(*pair) for pair in
            [(3600, 1), (3600, 5), (100, 8)]] == [900, 720, 60]
    app = application(settings)
    monkeypatch.setattr(workflow, 'monotonic', lambda: 100.)
    app.scheduled = True
    app.deadline = 111.
    app.current_backup_id = 'current'
    app.ledger.pending_workflow_backups = lambda: []
    app.journal.expect_archive_verification('old', NOW)
    app.ledger.verify_backup_step = lambda *a, **kw: pytest.fail('started short idle tail')
    business = {'state': 'COMPLETE', 'session': DAY}
    assert app._verify_sealed_deliveries(business) == business
    assert app.journal.pending_archive_verifications(None, NOW) == ['old']


def test_superseded_verified_capture_rule_rechecks_only(settings):
    import hashlib
    import json

    from china_stock_sim.common.validator_sources import sealed_rules
    from china_stock_sim.scheduler.state import WorkflowJournal

    j = WorkflowJournal(settings)
    day, target = '2038-01-04', '2038-01-05'
    now = datetime.fromisoformat(day + 'T19:00:00+08:00')
    ids = ['daily-workflow-' + policy_digest(i) for i in range(7)]
    j.start('base', now=now)
    j.context('base', now=now, business_session=day, target_session=target)
    def manifest(key):
        return json.dumps({'backup_id':key, 'state':'COMPLETE'}).encode()

    for index, key in enumerate(ids):
        versions = [[name, 28, 57+index] for name in ('LLM','S1','S1-LT','S4')]
        folder = settings.root / 'data/backups/ledger' / key
        folder.mkdir(parents=True)
        (folder/'ledger.sqlite3').write_bytes(b'db')
        (folder/'manifest.json').write_bytes(manifest(key))
        j.expect_evening_capture(day, target, key, versions, now)
        j.evening_delivery(day, target, key, now, versions=versions)
        j.evening_delivery(day, target, key, now, sealed=True)
        j.record_archive_verification(key, now, {'state':'READY','backup_id': key,
            'manifest_sha256': hashlib.sha256(manifest(key)).hexdigest(),
            'verification_rules_digest': policy_digest('old')}, 'base')
    j.finish('base', now=now, state='COMPLETE')
    original = j.read_current()['evenings'][target]['deliveries']
    def queue():
        return j.pending_archive_verifications(target, now)
    assert queue() == [ids[-1]]
    for key in ids:
        j.save_task('backup-verify:'+key, now=now, state='WAITING', result={
            'state':'WAITING','backup_id':key,'reason':'BACKUP_VERIFICATION_BUDGET_EXHAUSTED',
            'recheck_target':target,'recheck_manifest_sha256':hashlib.sha256(manifest(key)).hexdigest()})
    assert queue() == [ids[-1]]
    j.start('schedule', now=now, metadata={'scheduled':True})
    j.context('schedule', now=now, business_session=day, target_session=target)
    assert all(j.get_task('backup-verify:'+key)['state']=='SKIPPED' for key in ids[:-1])
    assert j.read_current()['evenings'][target]['deliveries'] == original
    assert queue()==[ids[-1]]
    assert j.pending_archive_verifications('2038-01-06', now)==[ids[-1]]
    j.record_archive_verification(ids[-1], now, {'state':'READY','backup_id':ids[-1],
        'manifest_sha256':hashlib.sha256(manifest(ids[-1])).hexdigest(),
        'verification_rules_digest':policy_digest(sealed_rules())}, 'schedule')
    assert queue()==[]
    (settings.root/'data/backups/ledger'/ids[1]/'manifest.json').write_bytes(b'damaged')
    (settings.root/'data/backups/ledger'/ids[2]/'failure.json').write_bytes(b'{}')
    j.save_task('backup-verify:'+ids[3], now=now, state='FAILED', result={'reason':'INTEGRITY_ERROR'})
    j.save_task('backup-verify:'+ids[4], now=now, state='WAITING', result={'reason':'BACKUP_EVIDENCE_CHANGED'})
    assert set(queue())==set(ids[1:5])


def test_weekly_progress_resumes_without_default_cooldown_and_stops_on_stall(settings):
    now = datetime.fromisoformat("2026-12-19T12:00:00+08:00")
    app = WorkflowApplication(settings, clock=lambda: now, test_mode=True)
    app.scheduled = True
    app.run_id = "weekly-resume"
    app.journal.start(app.run_id, now=now)
    app.deadline = monotonic() + 600
    app.steps = []
    key = "backup-weekly:2026-W51"

    def pending(total, gained, **extra):
        app.continuation_units = []
        app._step(key, lambda: {
            "state": "WAITING", "reason": "WEEKLY_CHECK_PENDING", "backup_id": "same",
            "verification_phase": "strategy", **extra,
            "verification_progress": {"units_completed": total, "units_this_call": gained},
        })
        return app.journal.get_task(key).get("next_retry_at")

    assert not pending(9, 9)
    assert app.continuation_units == [[key, 9, "strategy"]]
    assert not pending(11, 2)
    assert app.continuation_units == [[key, 11, "strategy"]]
    assert pending(11, 2) and not app.continuation_units
    key = "backup-weekly:2026-W52"
    assert pending(11, 0) and not app.continuation_units
    key = "backup-weekly:2026-W53"
    retry = "2026-12-19T12:05:00+08:00"
    assert pending(12, 1, next_retry_at=retry) == retry and not app.continuation_units
