"""Regressions for the overnight recovery paths on isolated project roots."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic

import pytest
from execution_fixtures import CODES, advance, execution_book, set_quote, source
from test_project_completion_audit import completed_workflow
from test_workflow_acceptance import offline_application

from china_stock_sim.ledger import statement_inputs
from china_stock_sim.ledger.evidence import document
from china_stock_sim.ledger.store import read_snapshot
from china_stock_sim.market.events import merge_events, replay_event_evidence
from china_stock_sim.market.statement_changes import changes, install
from china_stock_sim.market.storage import digest
from china_stock_sim.market.update import MarketUpdater
from china_stock_sim.reporting import ledger as reporting

assert execution_book


def test_event_order_is_stable_and_the_two_published_encodings_are_readable():
    event = {'code': CODES[0], 'provider': 'baostock', 'event_id': 'one',
             'proposal_date': '2026-08-25', 'record_date': '2026-10-21',
             'ex_date': '2026-10-22', 'payment_date': '2026-10-22',
             'share_listing_date': None, 'cash_per_share': '0.03',
             'bonus_per_share': '0', 'capital_per_share': '0',
             'status': 'PROPOSED', 'kind': 'DISTRIBUTION',
             'fetched_at': '2026-11-19T20:00:00+08:00', 'available_at': '2026-11-19T20:00:00+08:00'}
    other = {**event, 'provider': 'eastmoney', 'event_id': 'two',
             'status': 'CANCELLED', 'proposal_date': '2026-04-15'}
    ordinary = merge_events([event, other])
    assert ordinary == merge_events([other, event, event])
    assert ordinary[0]['status'] == 'UNKNOWN'
    assert ordinary[0]['proposal_date_candidates'] == ['2026-04-15', '2026-08-25']
    assert 'CONFLICT_EVENT_STATUS' in ordinary[0]['conflicts']
    for historical in ('2026-08-25', None):
        result = replay_event_evidence(lambda: merge_events([event, other]),
            lambda rows, value=historical: rows[0]['proposal_date'] == value)
        assert result[0]['status'] == 'PROPOSED'
        assert result[0]['conflicts'] == []
    assert merge_events([event, other]) == ordinary


def test_change_cursor_finds_already_written_observation_at_future_visibility(execution_book):
    repository = execution_book.market.repository
    before = repository.path.read_bytes()
    assert changes(repository, None, '2026-11-03T18:10:00+08:00') is None
    assert repository.path.read_bytes() == before
    assert install(repository)['state'] == 'APPLIED'
    assert install(repository)['state'] == 'ALREADY_APPLIED'
    row = {'code': CODES[0], 'date': '2026-11-03', 'available_at': '2026-11-03T20:00:00+08:00'}
    checkpoint = changes(repository, None, '2026-11-03T18:10:00+08:00')['token']
    raw = source([{'date': row['date']}], '2026-11-03T19:00:00+08:00')
    repository.put('bar', [row], raw)
    appended = changes(repository, checkpoint, '2026-11-03T19:30:00+08:00')
    assert appended['changes'] == [('bar', CODES[0], row['date'])]
    crossed = changes(repository, appended['token'], row['available_at'])
    assert crossed['changes'] == [('bar', CODES[0], row['date'])]
    assert crossed['token']['sequence'] == appended['token']['sequence']
    with repository.connection(write=True) as db:
        db.execute("UPDATE observations SET code=code WHERE kind='bar'")
    assert changes(repository, crossed['token'], row['available_at'])['changes'] is None


def test_workflow_warm_review_checks_one_statement_and_still_finds_old_price(execution_book, monkeypatch):
    book = execution_book
    assert install(book.market.repository)['state'] == 'APPLIED'
    app = completed_workflow(book)
    assert app.run()['state'] == 'COMPLETE'
    evaluations = []
    original = statement_inputs._statement_queries

    def note(statement, day, scope, owner, *args):
        if owner == 'LLM':
            evaluations.append(day)
        return original(statement, day, scope, owner, *args)

    with monkeypatch.context() as scoped:
        scoped.setattr(statement_inputs, '_statement_queries', note)
        with book.statement_input_review_scope():
            result = book.statement_input_changes('LLM', '2026-11-03')
    assert result['state'] == 'READY'
    assert len(evaluations) == 1
    before = book.daily_statement('LLM', '2026-11-02')
    fills = book.fills('LLM')['rows']
    advance(book, '2026-11-03', at='22:00:00')
    set_quote(book, CODES[0], '2026-11-02', '11.00', fetched=book._now().isoformat())
    warmed = offline_application(book)
    assert warmed.run()['state'] == 'COMPLETE'
    assert book.daily_statement('LLM', '2026-11-02')['market_value_fen'] > before['market_value_fen']
    assert book.fills('LLM')['rows'] == fills


def test_locked_commit_rolls_back_and_same_operation_applies_once(execution_book):
    book = execution_book
    payload = {'effective_date': '2026-10-30', 'step': 'lock-proof', 'status': 'SUCCEEDED'}
    before = book.revision_state('LLM')
    with closing(sqlite3.connect(book.settings.database)) as reader:
        reader.execute('BEGIN')
        assert reader.execute('SELECT COUNT(*) FROM account_state').fetchone()[0]
        waiting = book.record_step_result('LLM', payload, operation_id='lock-retry',
                                          expected_revision=before['account_revision'])
        assert waiting['state'] == 'BUSY' and waiting['transaction_phase'] == 'COMMIT'
        reader.rollback()
    assert book.revision_state('LLM') == before
    first = book.record_step_result('LLM', payload, operation_id='lock-retry',
                                    expected_revision=before['account_revision'])
    other = book.record_step_result('LLM', payload, operation_id='lock-retry',
                                    expected_revision=before['account_revision'])
    assert first['state'] == 'APPLIED' and other['state'] == 'ALREADY_APPLIED'
    assert first['commit_id'] == other['commit_id']


def test_midnight_reuse_requires_automatic_request_and_matching_freshness(execution_book):
    root = execution_book.root
    config = Path(__file__).resolve().parents[1] / 'configs/preparation.toml'
    (root / 'configs/preparation.toml').write_bytes(config.read_bytes())
    now = datetime.fromisoformat('2026-11-04T00:30:00+08:00')
    cutoff = datetime.fromisoformat('2026-11-03T18:10:00+08:00')
    prior = source([{'code': CODES[0]}], '2026-11-03T21:30:00+08:00', provider='baostock')
    params = {'code': CODES[0], 'year': 2026}
    identity = {'source': 'baostock', 'adapter': '1', 'query': 'dividends', 'params': params}

    def request(automatic, earliest):
        updater = MarketUpdater(root, download=False, providers={}, clock=lambda: now,
                                reuse_business_session=automatic)
        ref = updater.repository.save_raw(prior)
        updater.repository.save_state('requests', digest(identity), {'state': 'OK', 'raw_reference': ref})
        updater.seen, updater.job = {}, {'issues': []}
        return updater._request('baostock', 'dividends', params, lambda raw: raw,
                                reuse_today=True, min_fetched_at=earliest)

    assert request(True, cutoff) == prior
    assert request(False, cutoff) is None
    assert request(True, now) is None


def test_report_resume_requires_complete_matching_generation(execution_book, monkeypatch):
    book = execution_book
    completed_workflow(book)
    first = reporting.recover_ledger_report(book.settings, book)
    assert first and first['published']
    old_html = book.settings.report.read_bytes()
    old_manifest = json.loads((book.settings.report.parent / '.publication.json').read_text())
    old_assets = {name: checksum for name, checksum in old_manifest['files'].items()
                  if '/strategies/' in name and '/strategies/LLM-' not in name
                  and '/strategies/S1-' not in name and '/strategies/S1-LT-' not in name}
    assert old_assets
    revision = book.revision_state('LLM')['account_revision']
    assert book.record_step_result('LLM', {
        'effective_date': '2026-11-03', 'step': 'report proof', 'status': 'SUCCEEDED'},
        operation_id='new-report-revision', expected_revision=revision)['state'] == 'APPLIED'
    assert reporting.recover_ledger_report(book.settings, book) is None
    original = reporting.atomic_text

    def fail_before_html(path, value):
        if path == book.settings.report:
            raise OSError('interrupted before switch')
        return original(path, value)

    with monkeypatch.context() as scoped:
        scoped.setattr(reporting, 'atomic_text', fail_before_html)
        with pytest.raises(OSError, match='interrupted before switch'):
            reporting.write_ledger_report(book.settings, read_snapshot(book.settings), ledger=book)
    assert book.settings.report.read_bytes() == old_html
    assert all(reporting._publication_hash(book.root / name) == checksum
               for name, checksum in old_assets.items())
    reporting.write_ledger_report(book.settings, read_snapshot(book.settings), ledger=book)
    assert reporting.recover_ledger_report(book.settings, book)


def test_each_deferred_backup_restores_its_own_revision(execution_book, tmp_path):
    book = execution_book
    completed_workflow(book)

    def revisions():
        rows = [book.revision_state(a['account_id']) for a in book.list_accounts()]
        return sorted([row['account_id'], row['account_revision'], row['report_revision']] for row in rows)

    ids = ['daily-workflow-' + character * 64 for character in 'ab']
    initial = revisions()
    assert book.capture_workflow_backup(ids[0], initial)['state'] == 'READY'
    assert book.verify_backup(ids[0])['state'] != 'READY'
    proof = document(book.root, 'tests', {'change': 'between captures'})
    assert book.record_step_result('LLM', {
        'effective_date': '2026-11-03', 'step': 'revision proof', 'status': 'SUCCEEDED',
        'evidence': proof}, operation_id='between-captures',
        expected_revision=book.revision_state('LLM')['account_revision'])['state'] == 'APPLIED'
    latest = revisions()
    assert latest != initial
    assert book.capture_workflow_backup(ids[1], initial)['state'] == 'STALE_ACCOUNT'
    assert book.capture_workflow_backup(ids[1], latest)['state'] == 'READY'
    assert [row['backup_id'] for row in book.pending_workflow_backups()] == ids
    for backup_id, expected in zip(ids, (initial, latest), strict=True):
        assert book.finish_workflow_backup(backup_id)['state'] == 'COMPLETE'
        target = tmp_path / backup_id
        assert book.verify_backup(backup_id)['state'] == 'READY'
        restored = book.restore_backup(backup_id, target)
        # Market observations are restored separately by the existing contract.
        assert restored['state'] in {'RESTORED', 'RESTORED_AUDIT_PARTIAL'}, restored
        with closing(sqlite3.connect(target / 'data/state/ledger.sqlite3')) as db:
            rows = db.execute('SELECT account_id,data FROM account_state ORDER BY account_id').fetchall()
            assert [[account, json.loads(body)['account_revision'], json.loads(body)['report_revision']]
                    for account, body in rows] == expected
    assert not book.pending_workflow_backups()


def test_damaged_capture_can_be_replaced_without_losing_diagnostics(execution_book):
    book = execution_book
    completed_workflow(book)
    assert book.record_step_result('LLM', {
        'effective_date': '2026-11-03', 'step': 'new backup revision', 'status': 'SUCCEEDED'},
        operation_id='new-backup-revision',
        expected_revision=book.revision_state('LLM')['account_revision'])['state'] == 'APPLIED'
    app = offline_application(book)
    app.run_id = 'backup-capture-recovery'
    app.deadline = monotonic() + 60
    app.journal.start(app.run_id, now=book._now())
    app.scheduled = app.defer_backup = True
    first = app._backup('2026-11-03')
    assert first['state'] == 'WAITING'
    corrupt = book.root / 'data/backups/ledger' / first['backup_id'] / 'ledger.sqlite3'
    corrupt.write_bytes(b'isolated corruption')
    book.test_now[0] += timedelta(minutes=16)
    app.defer_backup = False
    second = app._backup('2026-11-03')
    assert second['state'] == 'COMPLETE'
    assert second['backup_id'] != first['backup_id']
    assert book.verify_backup(second['backup_id'])['state'] == 'READY'
    assert corrupt.read_bytes() == b'isolated corruption'
    failed = app.journal.get_task('backup-finish:' + first['backup_id'])
    assert failed['result']['reason'] == 'CAPTURED_BACKUP_UNAVAILABLE'


def test_completed_capture_queue_rechecks_failure_marker_and_manifest(execution_book, monkeypatch):
    book = execution_book
    identity = 'daily-workflow-' + 'a' * 64
    folder = book.root / 'data/backups/ledger' / identity
    folder.mkdir(parents=True)
    manifest = folder / 'manifest.json'
    manifest.write_text('{"state":"COMPLETE"}')
    (folder / 'capture.json').write_text(json.dumps({
        'backup_id': identity, 'configuration': [], 'created_at': '2026-11-27T22:00:00+08:00'}))
    original = Path.read_text
    reads = []
    def counted(path, *args, **kwargs):
        if path == manifest:
            reads.append(path)
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'read_text', counted)
    assert book.pending_workflow_backups() == book.pending_workflow_backups() == []
    assert len(reads) == 1
    flag = folder / 'failure.json'
    flag.write_text('{}')
    assert book.pending_workflow_backups()[0]['previous_failure'] is True
    flag.unlink()
    assert not book.pending_workflow_backups()
    revised = folder / 'replacement.json'
    revised.write_text('{"state":"REOPENED"}')
    revised.replace(manifest)
    assert book.pending_workflow_backups()[0]['backup_id'] == identity
    manifest.unlink()
    assert book.pending_workflow_backups()[0]['backup_id'] == identity
