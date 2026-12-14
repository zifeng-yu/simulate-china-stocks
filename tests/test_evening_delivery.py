"""Real four-account workflow with deterministic external inputs and restart boundaries."""

import hashlib
import json
from datetime import timedelta

import pytest
from execution_fixtures import FIRST, PREVIOUS, execution_book
from test_strategy_acceptance import strategy_world
from test_strategy_four_workflow import ACCOUNT, enable
from test_workflow_application import application

from china_stock_sim.config import load_settings
from china_stock_sim.ledger import LedgerService
from china_stock_sim.market.disclosure_collect import DisclosureCollector
from china_stock_sim.reporting import delivery

assert execution_book and strategy_world


@pytest.mark.parametrize("recover_after,interrupt,backlog", [
    (0, False, False), (2, False, False), (0, True, False), (0, False, True)])
def test_automatic_four_freezes_and_revision_archives(strategy_world, monkeypatch, recover_after, interrupt, backlog):
    _check_four_deliveries(strategy_world, monkeypatch, recover_after, interrupt, backlog)


def test_observed_four_freezes_end_and_automatic_intermediate_verification(strategy_world, monkeypatch):
    _check_four_deliveries(strategy_world, monkeypatch, 0, False, False, observed=True)


def test_budget_handoff_protects_intermediate_revision_before_llm_even_after_crash(strategy_world, monkeypatch):
    _check_four_deliveries(strategy_world, monkeypatch, 0, False, False, budget_handoff=True)


@pytest.mark.parametrize('case,reason', [
    ('no_progress', None), ('protected', None),
    ('rollover', 'HANDOFF_TARGET_CHANGED'), ('cutoff', 'RUN_BUDGET_EXHAUSTED'),
    ('near_cutoff', 'RUN_BUDGET_EXHAUSTED'), ('short_budget', 'RUN_BUDGET_EXHAUSTED'),
    ('revision', 'BACKUP_REVISIONS_CHANGED'), ('duplicate', 'HANDOFF_ALREADY_CAPTURED'),
    ('capture_error', 'STEP_FAILED'), ('contended', 'RUN_BUDGET_EXHAUSTED'),
    ('missing', 'STEP_FAILED'), ('read_error', 'RUN_BUDGET_EXHAUSTED'),
    ('save_error', 'RUN_BUDGET_EXHAUSTED'), ('budget_after_capture', 'PLANNING_WINDOW_RESERVED'),
])
def test_budget_capture_rechecks_live_state_without_creating_new_work(settings, case, reason):
    from datetime import datetime
    from types import SimpleNamespace

    from china_stock_sim.application.workflow import WorkflowApplication
    from china_stock_sim.scheduler.workspace import writer_lock

    enable(settings)
    settings.raw['schedule']['enabled'] = settings.raw['market']['enabled'] = True
    when = [datetime.fromisoformat(PREVIOUS + 'T19:20:00+08:00')]
    app = WorkflowApplication(settings, clock=lambda: when[0], test_mode=True)
    app.observing = app.scheduled = True
    app.run_id = 'handoff-before'
    app.journal.start(app.run_id, now=when[0], metadata={'scheduled': True})
    app.journal.context(app.run_id, now=when[0], business_session=PREVIOUS, target_session=FIRST)
    app._remaining = lambda: 0
    app._versions = lambda: [['S1', 23, 27]]
    key = 'plan:' + FIRST + ':S1'
    app.steps = [{'step': key, 'state': 'FROZEN', 'plan_id': 'plan-known'}]
    app.continuation_units = [] if case == 'no_progress' else [[key, 'plan-known']]
    if case == 'protected':
        app.journal.evening_delivery(PREVIOUS, FIRST, 'known', when[0], versions=app._versions())
    app._defer_budget_capture(PREVIOUS, FIRST)
    app.journal.finish(app.run_id, now=when[0], state='PARTIAL')
    keys = [k for k in app.journal.read_current()['tasks'] if k.startswith('budget-capture:')]
    if reason is None:
        assert not keys
        return
    [task_key] = keys
    when[0] += timedelta(minutes=15)
    if case == 'contended':
        with writer_lock(settings), pytest.raises(RuntimeError, match='已有进程'):
            app.run(scheduled=True, download=True)
    else:
        if case == 'near_cutoff':
            when[0] = datetime.fromisoformat(FIRST + 'T08:59:59+08:00')
        if case == 'cutoff':
            when[0] = datetime.fromisoformat(FIRST + 'T09:00:00+08:00')
        app.run_id = 'handoff-after'
        app.journal.start(app.run_id, now=when[0])
        app._remaining = lambda: 2 if case == 'short_budget' else 3600
        if case == 'revision':
            app._versions = lambda: [['S1', 23, 28]]
        if case == 'duplicate':
            app.journal.evening_delivery(PREVIOUS, FIRST, 'known', when[0], versions=app._versions())
        if case == 'missing':
            saved = app.journal.get_task(task_key)['result']
            del saved['versions']
            app.journal.save_task(task_key, now=when[0], state='WAITING', result=saved)
        def capture(*args):
            if case == 'budget_after_capture':
                app._remaining = lambda: 0
                return {'state': 'READY'}
            if case != 'capture_error':
                pytest.fail('invalid handoff started a capture')
            raise OSError('fixture capture unavailable')
        app.ledger = SimpleNamespace(capture_workflow_backup=capture, pending_workflow_backups=lambda: [])
        def unavailable(*args, **kwargs):
            raise OSError('unavailable')
        with pytest.MonkeyPatch.context() as mp:
            if case in {'read_error', 'near_cutoff', 'short_budget', 'cutoff'}:
                mp.setattr(app.journal, 'read_current', unavailable)
            if case == 'save_error':
                mp.setattr(app.journal, 'save_task', unavailable)
                app._versions = lambda: [['S1', 23, 28]]
            app._resume_budget_capture({'completed_session': PREVIOUS, 'plan_allowed': case != 'cutoff',
                                        'planning_target': FIRST if case != 'rollover' else '2026-11-02'})
    task = app.journal.get_task(task_key)
    assert task['result']['reason'] == reason
    assert task['result']['run_id'] == 'handoff-before'
    evening = app.journal.read_current()['evenings'][FIRST]
    if case in {'capture_error', 'budget_after_capture'}:
        assert task['result']['backup_id'] in evening['expected_captures'] and not evening.get('deliveries')
    else:
        assert 'expected_captures' not in evening
    if case in {'capture_error', 'missing', 'read_error', 'save_error'}:
        assert app.steps[-1]['state'] == 'FAILED'
    if case in {'near_cutoff', 'short_budget', 'cutoff'}:
        assert len(app.steps) == 1


def _check_four_deliveries(strategy_world, monkeypatch, recover_after, interrupt, backlog, *,
                           observed=False, budget_handoff=False):
    book, app, model = application(strategy_world)
    config = book.settings.raw
    config['schedule']['enabled'] = config['market']['enabled'] = True
    created = book.create_account({'account_id': ACCOUNT, 'strategy_id': 'S4', 'initial_cash_fen': 5000000},
                                  operation_id='create-evening-test')
    book.activate_simulation(ACCOUNT, {'target_session': FIRST}, operation_id='activate-evening-test',
                             expected_revision=created['account_revision'])
    enable(book.settings)
    seen = []
    def run_round():
        if not observed:
            return app.run(download=True, scheduled=True)
        from types import SimpleNamespace

        from china_stock_sim.application import workflow_cli
        from china_stock_sim.runtime import recording
        monkeypatch.setattr(workflow_cli, 'WorkflowApplication', lambda _: app)
        monkeypatch.setattr(recording, '_now', lambda: book.test_now[0].isoformat())
        def call():
            return workflow_cli.execute(SimpleNamespace(command='workflow-run', scheduled=True, download=True), book.root)

        result, code = recording.run_observed(book.root, 'workflow', call, scheduled=True)
        seen.append((result, code))
        return result
    if backlog:
        from china_stock_sim.ledger.kernel import digest
        old_id = 'daily-workflow-' + digest('older captured fixture')
        assert book.capture_workflow_backup(old_id, app._versions())['state'] == 'READY'
        finish_capture = app._finish_captured_backup
        def after_finance(row, day):
            assert book.get_plan_header(ACCOUNT, target_session=FIRST)
            return finish_capture(row, day)
        monkeypatch.setattr(app, '_finish_captured_backup', after_finance)
    # Original three accounts use already acquired fixture data. No provider or model network.
    monkeypatch.setattr(app, '_collect', lambda *a, **kw: {'state': 'COMPLETE'})
    monkeypatch.setattr(app.data, 'refresh_month_end', lambda *a, **kw: {'state': 'COMPLETE'})
    attempts = []
    class Collector(DisclosureCollector):
        def __init__(self, root, *, clock):
            super().__init__(root, clock=clock, transport=self.fetch, sleeper=lambda _: None)

        def fetch(self, kind, params, timeout, *, max_bytes=None):
            if kind != 'cninfo':
                raise ValueError('fixture fallback unavailable')
            if params['seDate'].startswith(PREVIOUS) and params['column'] == 'szse':
                attempts.append(self.state['batches'])
                if self.state['batches'] <= recover_after:
                    raise ValueError('fixture source unavailable')
            return (json.dumps({'announcements': None, 'hasMore': False, 'totalRecordNum': 0,
                                'totalAnnouncement': 0}).encode(), self.now().isoformat(), 'https://www.cninfo.com.cn/')
    monkeypatch.setattr('china_stock_sim.application.workflow_strategy_four.DisclosureCollector', Collector)
    if budget_handoff:
        plan_step = app._plan_step
        def expire_before_llm(account, schedule):
            if account == 'LLM':
                app.deadline = 0
            return plan_step(account, schedule)
        monkeypatch.setattr(app, '_plan_step', expire_before_llm)
        paused = run_round()
        assert paused['state'] == 'PARTIAL' and paused['run_budget_exhausted']
        assert all(book.get_plan_header(a, target_session=FIRST) for a in ('S1', 'S1-LT', ACCOUNT))
        assert not model.calls
        [handoff_key] = [k for k in app.journal.read_current()['tasks'] if k.startswith('budget-capture:')]
        marker = app.journal.get_task(handoff_key)['result']
        identity, versions = marker['backup_id'], marker['versions']
        assert marker['run_id'] == paused['run_id'] and versions == app._versions()
        assert not (book.root / 'data/backups/ledger' / identity).exists()
        book.test_now[0] += timedelta(minutes=15)
        pin = app._pin_report
        def crash_at_pin(backup_id, *args):
            assert backup_id == identity and not model.calls
            raise KeyboardInterrupt
        monkeypatch.setattr(app, '_pin_report', crash_at_pin)
        monkeypatch.setattr(app, '_plan_step', plan_step)
        with pytest.raises(KeyboardInterrupt):
            run_round()
        assert book.check_workflow_capture(identity, versions) and not model.calls
        book.test_now[0] += timedelta(minutes=15)
        monkeypatch.setattr(app, '_pin_report', pin)
        actual_capture = book.capture_workflow_backup
        def once(backup_id, *args):
            assert backup_id != identity
            return actual_capture(backup_id, *args)
        monkeypatch.setattr(book, 'capture_workflow_backup', once)
        def protected_before_plan(account, schedule):
            assert app.journal.get_task(handoff_key)['result']['reason'] == 'HANDOFF_CAPTURE_PROTECTED'
            assert app.journal.read_current()['evenings'][FIRST]['deliveries'][identity]['versions'] == versions
            return plan_step(account, schedule)
        monkeypatch.setattr(app, '_plan_step', protected_before_plan)
    if interrupt:
        finish = delivery.finish
        def stop_after_commit(settings, backup_id, **kwargs):
            assert book.get_plan_header(ACCOUNT, target_session=FIRST)
            raise KeyboardInterrupt
        monkeypatch.setattr(delivery, 'finish', stop_after_commit)
        with pytest.raises(KeyboardInterrupt):
            run_round()
        monkeypatch.setattr(delivery, 'finish', finish)
        book.test_now[0] += timedelta(minutes=15)
    run_round()
    for _ in range(2):
        if book.get_plan_header(ACCOUNT, target_session=FIRST):
            break
        book.test_now[0] += timedelta(minutes=15)
        _, app, _ = application(strategy_world)
        config['market']['enabled'] = True
        monkeypatch.setattr(app, '_collect', lambda *a, **kw: {'state': 'COMPLETE'})
        monkeypatch.setattr(app.data, 'refresh_month_end', lambda *a, **kw: {'state': 'COMPLETE'})
        run_round()
    frozen = [book.get_plan(a, target_session=FIRST) for a in ('S1', 'S1-LT', 'LLM', ACCOUNT)]
    assert all(frozen), (attempts, app.journal.summary())
    assert len(model.calls) == 1 and not frozen[-1]['orders']
    if backlog:
        for _ in range(3):
            if not book.pending_workflow_backups():
                break
            run_round()
        assert not book.pending_workflow_backups()
        assert book.verify_backup(old_id)['state'] == 'READY'
    if recover_after:
        assert max(attempts) >= 3
    archives = list((book.root / 'reports/workflow-deliveries').iterdir())
    assert len(archives) >= 2
    if budget_handoff:
        monkeypatch.setattr(app, '_plan_step', plan_step)
        monkeypatch.setattr(book, 'capture_workflow_backup', actual_capture)
        assert identity in {folder.name for folder in archives}
        assert book.check_workflow_capture(identity, versions, allow_sealed=True)
        assert not book.pending_workflow_backups()
        isolated = book.root.parent / ('restore-' + identity)
        book.restore_backup(identity, isolated)
        restored = LedgerService(load_settings(isolated))
        assert restored.get_plan_header('LLM', target_session=FIRST) is None
        for account in ('S1', 'S1-LT', ACCOUNT):
            assert restored.get_plan(account, target_session=FIRST) == book.get_plan(account, target_session=FIRST)
    revisions = set()
    for folder in archives:
        sealed = delivery.finish(book.settings, folder.name)
        assert sealed == delivery.finish(book.settings, folder.name)
        revisions.add(next(r['report_revision'] for r in sealed['published'] if r['account_id'] == ACCOUNT))
        assert book.verify_backup(folder.name)['state'] == 'READY'
        versions = [[row['account_id'], row['account_revision'], row['report_revision']] for row in sealed['published']]
        assert not book.check_workflow_capture(folder.name, versions)
        assert book.check_workflow_capture(folder.name, versions, allow_sealed=True)
        assert (folder / book.settings.report.relative_to(book.root / 'reports')).is_file()
        if interrupt:
            isolated = book.root.parent / ('restore-' + folder.name)
            book.restore_backup(folder.name, isolated)
            restored = LedgerService(load_settings(isolated))
            for identity in ('S1', 'S1-LT', 'LLM'):
                expected = next(row for row in sealed['published'] if row['account_id'] == identity)
                assert restored.revision_state(identity)['report_revision'] == expected['report_revision']
                plan = restored.get_plan(identity, target_session=FIRST)
                if expected['report_revision'] == book.revision_state(identity)['report_revision']:
                    assert plan == book.get_plan(identity, target_session=FIRST)
                else:
                    assert plan is None or plan == book.get_plan(identity, target_session=FIRST)
            receipt = restored.get_plan_header(ACCOUNT, target_session=FIRST)
            revision = next(row['report_revision'] for row in sealed['published'] if row['account_id'] == ACCOUNT)
            assert bool(receipt) == (revision == book.revision_state(ACCOUNT)['report_revision'])
    assert len(revisions) >= 2
    repeated = run_round()
    if observed:
        from china_stock_sim.application.workflow_delivery_evidence import (
            delivery_evidence,
            necessary_run_end,
        )

        for _ in range(2):
            if all((app.journal.get_task('backup-verify:' + f.name) or {}).get('state') == 'COMPLETE' for f in archives):
                break
            repeated = run_round()
        assert 2 <= len(seen) <= 4
        evidence = delivery_evidence(book.settings, PREVIOUS, FIRST, book.test_now[0])
        owner = evidence['run_receipt']
        assert evidence['complete'] and owner['verified_capture_id'] == evidence['verified_capture_id']
        assert necessary_run_end(book.root, owner, evidence=evidence)
        assert any(r.get('target_close_required') and r['run_id'] == owner['run_id'] and code == 0 for r, code in seen)
        other = [app.journal.get_task('backup-verify:' + f.name)['result'] for f in archives if f.name != owner['verified_capture_id']]
        assert any(receipt['run_id'] != owner['run_id'] for receipt in other)
    assert repeated['strategy_four']['state'] == 'FROZEN'
    for folder in archives:
        auto = app.journal.get_task('backup-verify:' + folder.name)
        assert auto and auto['state'] == 'COMPLETE'
        receipt = auto['result']
        assert receipt['backup_id'] == folder.name and receipt['state'] == 'READY'
        manifest = book.root / 'data/backups/ledger' / folder.name / 'manifest.json'
        assert receipt['manifest_sha256'] == hashlib.sha256(manifest.read_bytes()).hexdigest()
    assert book.get_plan(ACCOUNT, target_session=FIRST) == frozen[-1] and len(model.calls) == 1


def test_archived_published_report_survives_live_replacement(settings):
    path = settings.report
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('historical report')
    exported = path.parent / 'example.csv'
    exported.write_text('historical export')
    published = [{'account_id': 'S1', 'account_revision': 1, 'report_revision': 2}]
    files = {p.relative_to(settings.root).as_posix(): delivery.checksum(p) for p in (path, exported)}
    (path.parent / '.publication.json').write_text(json.dumps(dict(files=files, published=published)))
    backup_id = 'daily-workflow-' + 'a' * 64
    delivery.pin_published(settings, backup_id, published)
    path.write_text('later report')
    exported.write_text('later export')
    receipt = delivery.finish(settings, backup_id)
    assert receipt['index_sha256'] == files[path.relative_to(settings.root).as_posix()]
    assert delivery.finish(settings, backup_id) == receipt
    folder = delivery.directory(settings, backup_id)
    assert (folder / exported.relative_to(settings.root / 'reports')).read_text() == 'historical export'
    (folder / exported.relative_to(settings.root / 'reports')).write_text('damaged export')
    with pytest.raises(ValueError, match='归档报告附件损坏'):
        delivery.check_inputs(settings, backup_id, published, verify_assets=True)


def test_report_reuses_unchanged_exports_and_rechecks_only_changed(settings, monkeypatch):
    main = settings.report
    main.parent.mkdir(parents=True, exist_ok=True)
    csv = main.parent / 'example.csv'
    main.write_text('index')
    csv.write_text('rows')
    files = {p: delivery.checksum(p) for p in [main, csv]}
    backup_id = 'daily-workflow-' + 'b' * 64
    published = [{'account_id': 'S4', 'account_revision': 1, 'report_revision': 1}]
    delivery.pin(settings, backup_id, None, [], files, published)
    hashed = []
    checksum = delivery.checksum
    def counted(path):
        hashed.append(path.name)
        return checksum(path)
    monkeypatch.setattr(delivery, 'checksum', counted)
    delivery.check_inputs(settings, backup_id, published, verify_assets=True)
    delivery.finish(settings, backup_id)
    delivery.finish(settings, backup_id)
    assert hashed.count(csv.name) == hashed.count(main.name) == 1
    saved = delivery.directory(settings, backup_id) / csv.relative_to(settings.root / 'reports')
    saved.write_text('ROWS')
    with pytest.raises(ValueError, match='归档报告附件损坏'):
        delivery.finish(settings, backup_id)
    assert hashed.count(csv.name) == 2 and hashed.count(main.name) == 1


@pytest.mark.parametrize(('financial_pending', 'seconds'), [(True, 0), (False, 117)])
def test_scheduled_archive_shares_one_deadline_across_captures(strategy_world, monkeypatch, financial_pending, seconds):
    from china_stock_sim.application import workflow
    book, app, _ = application(strategy_world)
    now = book.test_now[0].replace(hour=19, minute=11, second=0, microsecond=0)
    book.test_now[0] = now
    tick = [100]
    monkeypatch.setattr(workflow, 'monotonic', lambda: tick[0])
    deadlines = []
    def finish(backup_id, *, deadline):
        deadlines.append(deadline)
        return {'state': 'WAITING', 'reason': 'BACKUP_ARCHIVE_IN_PROGRESS', 'backup_id': backup_id}
    monkeypatch.setattr(app.ledger, 'finish_workflow_backup', finish)
    app.deadline, app.scheduled, app.evening_finance_pending = 3700, True, financial_pending
    for identity in ('A', 'B'):
        app._finish_captured_backup({'backup_id': identity}, FIRST)
        tick[0] += 5
    assert deadlines == ([] if financial_pending else [100 + seconds] * 2)


def test_three_accounts_visible_then_cutoff_receipt_during_shared_failure(strategy_world, monkeypatch):
    from datetime import datetime

    from china_stock_sim.market.disclosure_collect import save_state, state_value

    book, app, model = application(strategy_world)
    book.settings.raw['schedule']['enabled'] = True
    created = book.create_account({'account_id': ACCOUNT, 'strategy_id': 'S4', 'initial_cash_fen': 5000000},
                                  operation_id='create-waiting-test')
    book.activate_simulation(ACCOUNT, {'target_session': FIRST}, operation_id='activate-waiting-test',
                             expected_revision=created['account_revision'])
    enable(book.settings)
    quota = book.root/'data/state/disclosures'/f'target-{FIRST}.json'
    save_state(quota, {'target': FIRST, 'as_of': PREVIOUS, 'quota_contract': 'TARGET_RESOURCES',
        'status': 'PARTIAL', 'batches': 3, 'directories': 128, 'seconds': 373, 'pdf_count': 0,
        'pdf_bytes': 0, 'last_result': {'missing_windows': [{'market':'SZ', 'date':PREVIOUS}]}})
    initial = app.run(scheduled=True)
    assert initial['state'] == 'PARTIAL'
    frozen = [book.get_plan(a, target_session=FIRST) for a in ('S1','S1-LT','LLM')]
    assert all(frozen) and len(model.calls) == 1
    path = book.settings.report
    assert 'data-plan-status="WAITING_EVIDENCE"' in path.read_text()
    stamp = path.stat().st_mtime_ns
    app.run(scheduled=True)
    assert path.stat().st_mtime_ns == stamp
    book.test_now[0] = datetime.fromisoformat(FIRST + 'T09:00:01+08:00')
    def shared_failure(day, accounts, target, download, **kwargs):
        assert book.no_plan_status(ACCOUNT, FIRST)['reason'] == 'MISSED_CUTOFF'
        return app._step('data:external-wait', lambda: {'state':'WAITING_DATA','reason':'SOURCE_COOLDOWN'})
    monkeypatch.setattr(app, '_collect', shared_failure)
    result = app.run(scheduled=True)
    assert result['state'] == 'PARTIAL'
    assert 'data-plan-status="MISSED_CUTOFF"' in path.read_text()
    assert book.get_plan_header(ACCOUNT, target_session=FIRST) is None
    assert [book.get_plan(a,target_session=FIRST) for a in ('S1','S1-LT','LLM')] == frozen
    assert len(model.calls) == 1 and state_value(quota, {})['directories'] == 128


def test_completed_capture_projection_revalidates_mutated_inputs(tmp_path):
    from types import SimpleNamespace

    from china_stock_sim.market.storage import write_json
    from china_stock_sim.reporting import delivery

    settings = SimpleNamespace(root=tmp_path)
    backup_id = 'daily-workflow-' + 'a' * 64
    folder = delivery.directory(settings, backup_id)
    folder.mkdir(parents=True)
    (folder / 'index.html').write_text('capture')
    files = {'index.html': delivery.checksum(folder / 'index.html')}
    bundle = {'files': files, 'index': 'index.html', 'published': [], 'accounts': [], 'body': None}
    write_json(folder / 'inputs.json', bundle)
    write_json(folder / 'capture.json', {'backup_id': backup_id, 'published': [],
                                         'input_sha256': delivery.checksum(folder / 'inputs.json')})
    assert delivery.finish(settings, backup_id)['state'] == 'COMPLETE'
    assert delivery.finish(settings, backup_id)['state'] == 'COMPLETE'
    (folder / 'inputs.json').write_text('{}')
    with pytest.raises(ValueError, match='输入不一致'):
        delivery.finish(settings, backup_id)
