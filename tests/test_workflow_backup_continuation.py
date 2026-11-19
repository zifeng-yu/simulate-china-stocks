"""A verification pause preserves the existing recovery point and creation task."""

from copy import deepcopy
from datetime import datetime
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
    app._due = lambda *a: []
    app._report = lambda **kw: None
    app._plan = lambda *a: {'state': 'FROZEN'}
    app._remaining = lambda: 400
    app.ledger.revision_state = lambda account: {'simulation_start_session': '2026-11-02'}
    app.ledger.get_account_policy = lambda *a: {'definition': {'uses_model': False}}

    def pause(day):
        app.steps.append({'step': 'backup-verify:daily-original', 'state': 'WAITING',
                          'budget_exhausted': True})

    app._backup = pause
    result = app._run(False)
    assert result['state'] == 'PARTIAL' and result['budget_exhausted'] is True
    assert result['run_budget_exhausted'] is False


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
