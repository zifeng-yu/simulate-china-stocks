"""WP07/08: fresh dynamic guards around disposable, run-local semantic reuse."""

import json
import os
import sqlite3
from contextvars import copy_context
from copy import deepcopy
from datetime import datetime
from threading import Thread
from types import SimpleNamespace

import pytest
from execution_fixtures import CODES, advance, execution_book, set_quote
from test_project_completion_audit import completed_workflow
from test_workflow_acceptance import offline_application

from china_stock_sim.application.workflow import WorkflowApplication
from china_stock_sim.application.workflow_ledger import LedgerWorkflow
from china_stock_sim.ledger import LedgerService
from china_stock_sim.ledger import statement_inputs as inputs
from china_stock_sim.ledger.decision_evidence import verification_scope
from china_stock_sim.ledger.kernel import LedgerError, canonical
from china_stock_sim.market.events import normalize_eastmoney_events
from china_stock_sim.market.repository import MarketRepository
from china_stock_sim.market.service import MarketDataService

assert execution_book

DAY = '2026-11-03'
EARLY = DAY + 'T19:00:00+08:00'
LATE = DAY + 'T21:00:00+08:00'


def _independent_review(root, now, old_rules, send):
    """Exercise only the scheduled statement and recovery phases on the fixture in a fresh process."""
    import socket
    from unittest.mock import patch

    from china_stock_sim.application import workflow_due
    from china_stock_sim.config import load_settings
    from china_stock_sim.runtime import recording

    with (patch.object(socket.socket, 'connect', side_effect=AssertionError('network prohibited')),
          patch('china_stock_sim.market.service.timestamp', return_value=now.isoformat())):
        settings = load_settings(root)
        settings.raw['schedule']['enabled'] = settings.raw['execution']['enabled'] = True
        app = WorkflowApplication(settings, clock=lambda: now, test_mode=True)
        if old_rules:
            # Simulate a superseded release only for the two disposable accelerators.
            inputs.verification_identity = workflow_due.verification_identity = lambda: 'a' * 64
        observations = {}

        def phases(download):
            assert not download
            schedule = app._schedule()
            assert schedule['completed_session'] == DAY
            observations['invocation'] = recording.invocation_location()
            observations['refresh'] = app._refresh_inputs('LLM', DAY, reuse_schedule=schedule)
            observations['due'] = app._due('LLM', schedule)
            return {'state': 'READY', 'session': DAY, 'target_session': schedule['planning_target']}

        app._run = phases
        result, _ = recording.run_observed(root, 'workflow',
            lambda: (app.run(scheduled=True, download=False), 0), scheduled=True)
        assert result['state'] == 'READY', result
        send.send(observations)
        send.close()


def test_review_release_change_then_two_independent_reuses_and_late_price(execution_book, record_property):
    from multiprocessing import get_context

    from china_stock_sim.market.statement_changes import install

    book = execution_book
    assert install(book.market.repository)['state'] == 'APPLIED'
    completed_workflow(book)
    ctx = get_context('spawn')
    index = inputs._review_index(book.root, 'LLM')
    original_fills = book.fills('LLM')['rows']
    before = {day: book.daily_statement('LLM', day) for day in ('2026-11-02', DAY)}
    initial = book.revision_state('LLM')
    measurements = []

    def run(which, at):
        advance(book, DAY, at=at)
        expected = book.statement_input_changes('LLM', DAY)
        receive, send = ctx.Pipe(duplex=False)
        process = ctx.Process(target=_independent_review,
                              args=(book.root, book._now(), which == 'old', send))
        process.start()
        send.close()
        process.join(90)
        if process.is_alive():
            process.terminate()
            process.join()
            pytest.fail('isolated review process did not finish')
        assert process.exitcode == 0
        observed = receive.recv()
        receive.close()
        date, invocation = observed['invocation']
        logfile = book.root / 'logs/runtime' / date / (invocation + '.jsonl')
        rows = [json.loads(line) for line in logfile.read_text().splitlines()]
        assert rows[0]['event'] == 'START' and rows[-1]['event'] == 'END' and not rows[-1]['dropped_events']
        stages = {r['stage_id']: r for r in rows if r['event'] == 'STAGE_END'}
        proof = next(r for r in rows if r.get('kind') == 'workflow.due_proof')
        assert stages[proof['stage_id']]['stage'] == 'workflow.input_review'
        reviews = [(stages[r['stage_id']]['stage'], r['reason'], r['reviewed_dates'], r['changed'])
                   for r in rows if r.get('kind') == 'workflow.statement_review']
        body = json.loads(index.read_bytes())['body']
        assert body['binding']['validator'] == ('a' * 64 if which == 'old' else inputs.verification_identity())
        measurements.append({'case': which, 'invocation': invocation, 'pid': rows[0]['pid'],
            'proof': proof['reason'], 'reviews': reviews, 'index_roll': body['roll'],
            'proof_ms': proof['active_ms'], 'review_ms': [row['active_ms'] for row in rows
                if row.get('kind') == 'workflow.statement_review'],
            'full_from': expected['affected_from'], 'full_through': expected['affected_through'],
            'index_sequence': body['token']['sequence'], 'market_sequence':
            book.market.statement_changes(None, knowledge_cutoff=book._now().isoformat())['token']['sequence'],
            'input_seconds': stages[proof['stage_id']]['metrics']['elapsed_seconds'],
            'recovery_seconds': next(r['metrics']['elapsed_seconds'] for r in stages.values()
                                     if r['stage'] == 'workflow.recovery')})
        refreshed = observed['refresh']
        assert refreshed['state'] in {'APPLIED', 'ALREADY_APPLIED'}
        assert refreshed['changed'] == bool(expected['changes'])
        assert (refreshed.get('restate_from'), refreshed.get('restate_through')) == (
            expected['affected_from'], expected['affected_through'])
        if which == 'late':
            assert expected['affected_from'] == '2026-11-02' and expected['affected_through'] == DAY
            assert observed['due'] == ['2026-11-02', DAY]
            assert proof['reason'] == 'RELEVANT_OR_UNKNOWN_CHANGE'
            assert reviews[0][1] == 'INCREMENTAL_REVIEW' and reviews[0][3]
        else:
            assert not observed['due'] and book.revision_state('LLM') == initial
            if which in {'old', 'cold'}:
                assert proof['reason'] == 'NO_CURRENT_PROOF'
                assert reviews[0] == ('workflow.input_review', 'NO_CURRENT_INDEX', 3, False)
                assert reviews[1] == ('workflow.recovery', 'INCREMENTAL_REVIEW', 1, False)
            elif which == 'reset':
                assert proof['reason'] == 'MARKET_CHANGES_INCOMPLETE'
                assert reviews[0] == ('workflow.input_review', 'FULL_COMPARISON_REQUIRED', 3, False)
                assert reviews[1] == ('workflow.recovery', 'INCREMENTAL_REVIEW', 1, False)
            else:
                assert proof['reason'] == 'PROOF_REUSED' and not reviews

    run('old', '20:05:00')
    run('cold', '20:15:00')
    run('warm-1', '20:30:00')
    run('warm-2', '20:45:00')
    with book.market.repository.connection(write=True) as db:
        # An update invalidates the change feed even when the business facts stay identical.
        db.execute("UPDATE observations SET code=code WHERE kind='bar' AND session='2026-11-02'")
    run('reset', '20:50:00')
    advance(book, DAY, at='21:00:00')
    set_quote(book, CODES[0], '2026-11-02', '11.00', preclose='10.00', fetched=book._now().isoformat())
    run('late', '21:00:00')
    assert len({row['invocation'] for row in measurements}) == len(measurements)
    assert offline_application(book).run()['state'] == 'COMPLETE'
    for day, statement in before.items():
        revised = book.daily_statement('LLM', day)
        assert revised['closing_cash_fen'] == statement['closing_cash_fen']
        assert revised['valuation_status'] == 'FINAL' and revised['accounting_status'] == 'COMPLETE'
        assert revised['market_value_fen'] - statement['market_value_fen'] == (
            100000 if day == '2026-11-02' else 0)
        assert book.daily_statement('LLM', day, statement_revision=statement['statement_revision']) == statement
        if day == DAY:
            assert revised['daily_pnl_fen'] == statement['daily_pnl_fen'] - 100000
    final = book.revision_state('LLM')
    assert not final.get('restate_from') and book.fills('LLM')['rows'] == original_fills
    assert final['settled_through'] == final['valued_through'] == DAY
    record_property('review_measurements', measurements)


class Facts:
    def __init__(self):
        self.result = {'state': 'READY', 'data': [{'code': 'SH600000', 'date': DAY,
                        'close': '10.00'}], 'issues': []}
        self.fingerprint = 'original'
        self.fingerprints, self.queries = [], []

    def statement_input_fingerprint(self, method, kwargs):
        self.fingerprints.append((method, dict(kwargs)))
        return {'state': 'READY', 'fingerprint': self.fingerprint}

    def prices(self, **kwargs):
        self.queries.append(kwargs)
        return SimpleNamespace(as_dict=lambda: deepcopy(self.result))


def seed(book, *, account='S1', revision=1, query=None, identity=None):
    query = query or {'method': 'prices', 'kwargs': {'code': 'SH600000', 'start': DAY,
        'end': DAY, 'knowledge_cutoff': EARLY}, 'result': deepcopy(book.market.result)}
    row = {'session': DAY, 'statement_revision': revision, 'knowledge_cutoff': EARLY,
           'accounting_status': 'COMPLETE', 'valuation_status': 'FINAL',
           'account_revision': 0, 'data_evidence': [query]}
    with sqlite3.connect(book.settings.database) as db:
        db.execute('INSERT INTO daily_nav VALUES (?,?,?)',
                   (identity or f'nav:{revision}', account, canonical(row)))


@pytest.fixture
def book(settings, monkeypatch):
    import socket

    monkeypatch.setattr(socket.socket, 'connect', lambda *a: pytest.fail('must remain offline'))
    now = [datetime.fromisoformat(LATE)]
    value = LedgerService(settings, market=Facts(), clock=lambda: now[0], test_mode=True)
    value.initialize()
    value.test_now = now
    seed(value)
    return value


def review(book, *, account='S1', cutoff=EARLY):
    return book.statement_input_changes(account, DAY, knowledge_cutoff=cutoff)


def projection_counter(monkeypatch):
    actual, calls = inputs._projection, []

    def project(*args):
        calls.append(args[0])
        return actual(*args)

    monkeypatch.setattr(inputs, '_projection', project)
    return calls


def test_scope_reuses_semantics_but_rechecks_each_fingerprint_and_changes_no_files(book, monkeypatch):
    calls = projection_counter(monkeypatch)
    before = {str(p): p.read_bytes() for p in book.root.rglob('*') if p.is_file()}
    with book.statement_input_review_scope() as metrics:
        first = review(book)
        assert calls == ['prices', 'prices']
        assert review(book) == first
        later = review(book, cutoff=LATE)
        assert later == {**first, 'knowledge_cutoff': LATE}
        assert len(calls) == 2 and len(book.market.queries) == 1
        assert len(book.market.fingerprints) == 3 and metrics['hits'] == 4
        assert set(metrics) == {'hits', 'entries', 'bytes', 'disabled'}
    assert inputs._REVIEW_SCOPE.get() is None
    assert {str(p): p.read_bytes() for p in book.root.rglob('*') if p.is_file()} == before
    review(book)
    assert len(calls) == 4 and len(book.market.queries) == 2


def test_raw_json_projection_is_opt_in_and_default_stays_decoded(book):
    decoded = book._read('S1', lambda tx: tx.select('daily_nav', fields=('data_evidence',)))
    encoded = book._read('S1', lambda tx: tx.select('daily_nav', fields=('data_evidence',), decode_json=False))
    assert isinstance(decoded[0]['data_evidence'], list)
    assert json.loads(encoded[0]['data_evidence']) == decoded[0]['data_evidence']


@pytest.mark.parametrize('change', ['new_revision', 'same_id_bytes', 'other_account', 'validator'])
def test_static_projection_binds_exact_statement_identity_and_validator(book, monkeypatch, change):
    calls = projection_counter(monkeypatch)
    with book.statement_input_review_scope():
        review(book)
        if change == 'new_revision':
            seed(book, revision=2)
        elif change == 'same_id_bytes':
            with sqlite3.connect(book.settings.database) as db:
                row = json.loads(db.execute('SELECT data FROM daily_nav').fetchone()[0])
                row['data_evidence'][0]['result']['data'][0]['close'] = '11.00'
                db.execute('UPDATE daily_nav SET data=?', (canonical(row),))
        elif change == 'other_account':
            seed(book, account='LLM')
        else:
            monkeypatch.setattr(inputs, 'verification_identity', lambda: 'new-validator')
        result = review(book, account='LLM' if change == 'other_account' else 'S1')
        assert len(calls) >= 3
        assert result['state'] == ('CHANGED' if change == 'same_id_bytes' else 'READY')


def test_fresh_dependency_finds_same_clock_late_data_and_return_mutation_is_isolated(book):
    with book.statement_input_review_scope():
        assert review(book)['state'] == 'READY'
        book.market.result['data'][0]['close'] = '12.00'
        book.market.fingerprint = 'late-data'
        changed = review(book)
        assert changed['state'] == 'CHANGED'
        expected = deepcopy(changed)
        changed['changes'][0]['data_evidence']['result']['data'][0]['close'] = 'invented'
        assert review(book) == expected
        book.market.result['data'][0]['close'] = '13.00'
        book.market.fingerprint = 'later-data'
        assert review(book)['changes'][0]['after_hash'] != expected['changes'][0]['after_hash']


@pytest.mark.parametrize('fallback', ['absent', 'unavailable', 'capacity', 'entry_capacity',
                                     'cache_failure', 'cache_write_failure'])
def test_missing_proof_or_cache_failure_uses_full_query(book, monkeypatch, fallback):
    calls = projection_counter(monkeypatch)
    if fallback == 'absent':
        book.market.statement_input_fingerprint = None
    elif fallback == 'unavailable':
        book.market.statement_input_fingerprint = lambda *a: {'state': 'UNAVAILABLE'}
    elif fallback == 'capacity':
        monkeypatch.setattr(inputs, '_REVIEW_MAX_BYTES', 1)
    elif fallback == 'entry_capacity':
        monkeypatch.setattr(inputs, '_REVIEW_MAX_ENTRIES', 0)
    with book.statement_input_review_scope() as metrics:
        expected = review(book)
        if fallback in {'cache_failure', 'cache_write_failure'}:
            class Broken(dict):
                def get(self, *args):
                    if fallback == 'cache_failure':
                        raise OSError('disposable cache failed')
                    return None

                def __setitem__(self, *args):
                    raise OSError('disposable cache write failed')
            inputs._REVIEW_SCOPE.get()['values'] = Broken()
        assert review(book) == expected
        assert len(book.market.queries) == 2
        assert len(calls) >= 3
        if fallback in {'cache_failure', 'cache_write_failure'}:
            assert metrics['disabled']
        if fallback in {'capacity', 'entry_capacity'}:
            assert metrics['bytes'] == metrics['entries'] == 0


def test_cache_does_not_cross_ledger_adapter_or_nested_scope_and_clears_on_error(book):
    with pytest.raises(RuntimeError), book.statement_input_review_scope():
        review(book)
        other = LedgerService(book.settings, market=book.market, clock=book._clock, test_mode=True)
        review(other)
        with book.statement_input_review_scope():
            review(book)
        assert len(book.market.queries) == 3
        assert review(book)['state'] == 'READY'
        replacement = Facts()
        book.market = replacement
        review(book)
        assert len(replacement.queries) == 1
        raise RuntimeError('isolated interruption')
    assert inputs._REVIEW_SCOPE.get() is None


@pytest.mark.parametrize('failure', ['corrupt_fingerprint', 'corrupt_result', 'query_exception'])
def test_failures_never_reuse_old_success_or_become_cached_success(book, failure):
    with book.statement_input_review_scope():
        assert review(book)['state'] == 'READY'
        book.market.fingerprint = 'different'
        if failure == 'corrupt_fingerprint':
            book.market.statement_input_fingerprint = lambda *a: {'state': 'CORRUPT'}
        elif failure == 'corrupt_result':
            book.market.result['state'] = 'CORRUPT'
        else:
            book.market.prices = lambda **k: (_ for _ in ()).throw(OSError('unavailable'))
        for _ in range(2):
            with pytest.raises(LedgerError) as caught:
                review(book)
            assert caught.value.state == 'INTEGRITY_ERROR'
            if failure == 'corrupt_result':
                assert str(caught.value) == '账单输入原件损坏'


def test_new_cutoff_before_statement_is_rejected_even_when_compiled(book):
    with book.statement_input_review_scope():
        review(book)
        with pytest.raises(LedgerError) as caught:
            review(book, cutoff=DAY + 'T18:00:00+08:00')
        assert caught.value.state == 'INVALID_INPUT'


def test_copied_context_after_exit_cannot_reopen_cache_lifetime(book):
    with book.statement_input_review_scope() as metrics:
        review(book)
        context = copy_context()
    assert context.run(review, book)['state'] == 'READY'
    assert context.run(review, book)['state'] == 'READY'
    assert len(book.market.queries) == 3 and metrics['hits'] == 0


def test_copied_context_in_other_thread_uses_full_checks(book):
    results = []
    with book.statement_input_review_scope() as metrics:
        review(book)
        context = copy_context()
        thread = Thread(target=lambda: results.append(context.run(review, book)))
        thread.start()
        thread.join(5)
        assert not thread.is_alive() and results[0]['state'] == 'READY'
        assert len(book.market.queries) == 2 and metrics['hits'] == 0


def test_refresh_rechecks_inside_transaction_and_cas_still_applies(book):
    with book.statement_input_review_scope():
        assert review(book)['state'] == 'READY'
        book.market.result['data'][0]['close'] = '12.00'
        book.market.fingerprint = 'late'
        result = book.refresh_statement_inputs('S1', {'session': DAY, 'knowledge_cutoff': EARLY},
            operation_id='refresh', expected_revision=0)
        assert result['state'] == 'APPLIED' and result['changed']
        assert book.revision_state('S1')['restate_from'] == DAY
        before = book.settings.database.read_bytes()
        stale = book.refresh_statement_inputs('S1', {'session': DAY, 'knowledge_cutoff': EARLY},
            operation_id='stale-refresh', expected_revision=0)
        assert stale['state'] == 'STALE_ACCOUNT'
        assert book.settings.database.read_bytes() == before


def test_due_rechecks_new_financial_obligations_with_warm_input_cache(book):
    with sqlite3.connect(book.settings.database) as db:
        state = json.loads(db.execute("SELECT data FROM account_state WHERE account_id='S1'").fetchone()[0])
        state['simulation_start_session'] = DAY
        db.execute("UPDATE account_state SET data=? WHERE account_id='S1'", (canonical(state),))
    app = WorkflowApplication(book.settings, ledger=book, market=book.market,
                              clock=lambda: book.test_now[0], test_mode=True)
    schedule = {'completed_session': DAY, 'trading_sessions': [DAY]}
    with book.statement_input_review_scope():
        assert app._due('S1', schedule) == []
        with sqlite3.connect(book.settings.database) as db:
            db.execute('INSERT INTO orders VALUES (?,?,?)', ('new-order', 'S1', canonical({
                'target_session': DAY, 'status': 'PENDING', 'code': 'SH600000', 'plan_id': 'plan'})))
        assert app._due('S1', schedule) == [DAY]


def source(rows, fetched, **extra):
    return {'provider': 'isolated', 'adapter_version': 'test', 'rows': rows,
            'fetched_at': fetched, **extra}


def test_exact_coverage_cutoff_rechecks_future_raw_leaf_even_when_fingerprint_is_same(book, monkeypatch):
    repository = MarketRepository(book.root)
    leaf = repository.save_raw(source([], DAY + 'T20:00:00+08:00'))
    rows = [{'code': 'SH600000', 'date': DAY, 'purpose': 'events', 'start': DAY,
             'end': DAY, 'complete': True}]
    repository.put('coverage', rows, source(rows, EARLY, dependencies=[leaf]))
    market = book.market = MarketDataService(book.root)
    kwargs = {'code': 'SH600000', 'start': DAY, 'end': DAY, 'knowledge_cutoff': EARLY}
    original = market.event_coverage(**kwargs)
    assert original.state == 'WAITING_DATA'
    query = {'method': 'event_coverage', 'kwargs': kwargs, 'result': original.as_dict()}
    with sqlite3.connect(book.settings.database) as db:
        db.execute('DELETE FROM daily_nav')
    seed(book, query=query)
    early_fp = market.statement_input_fingerprint('event_coverage', kwargs)
    assert early_fp == market.statement_input_fingerprint('event_coverage', {**kwargs, 'knowledge_cutoff': LATE})
    assert market.event_coverage(**{**kwargs, 'knowledge_cutoff': LATE}).state == 'READY'
    calls = projection_counter(monkeypatch)
    with verification_scope(book.root, persist=True), book.statement_input_review_scope():
        assert review(book)['state'] == 'READY'
        assert review(book)['state'] == 'READY'
        changed = review(book, cutoff=LATE)
        assert changed['state'] == 'CHANGED'
        assert changed['changes'][0]['data_evidence']['result']['state'] == 'READY'
        assert len(calls) == 3  # Same original before projection; two distinct cutoff results.
    # Time-sensitive queries do not create transient persistent receipts.
    assert not (book.root / 'data/state/verification').exists()
    assert review(book, cutoff=LATE) == changed
    assert review(book)['state'] == 'READY'


def test_future_event_batch_member_with_same_fingerprint_rechecks_exact_cutoff(book, monkeypatch):
    from test_market_event_rebuild import row

    repository = MarketRepository(book.root)
    raw = source([row('SH600000')], LATE, provider='eastmoney_events')
    reference = repository.save_raw(raw)
    events = normalize_eastmoney_events(raw['rows'], 'SH600000', LATE, raw_reference=reference)
    members = repository.put('event', events, raw)
    batch = {'code': 'SH600000', 'date': DAY, 'batch_key': 'eastmoney:all', 'members': members}
    repository.put('event_batch', [batch], source([], EARLY, dependencies=[reference]),
                   key_fields=['code', 'batch_key'])
    market = book.market = MarketDataService(book.root)
    kwargs = {'code': 'SH600000', 'knowledge_cutoff': EARLY}
    original = market.events(**kwargs)
    assert original.ready and original.data == []
    later = {**kwargs, 'knowledge_cutoff': LATE}
    assert market.events(**later).ready and len(market.events(**later).data) == 1
    assert (market.statement_input_fingerprint('events', kwargs)
            == market.statement_input_fingerprint('events', later))
    with sqlite3.connect(book.settings.database) as db:
        db.execute('DELETE FROM daily_nav')
    seed(book, query={'method': 'events', 'kwargs': kwargs, 'result': original.as_dict()})
    calls = projection_counter(monkeypatch)
    # Neither old cross-cutoff proofs nor new exact-cutoff transient files are used.
    monkeypatch.setattr(inputs, '_receipt', lambda *a: pytest.fail('time-sensitive durable receipt read'))
    monkeypatch.setattr(inputs, '_save_receipt', lambda *a, **k: pytest.fail('transient receipt write'))
    with verification_scope(book.root, persist=True), book.statement_input_review_scope():
        assert review(book)['state'] == 'READY'
        assert review(book)['state'] == 'READY'
        changed = review(book, cutoff=LATE)
        assert changed['state'] == 'CHANGED' and len(calls) == 3
        evidence = changed['changes'][0]['data_evidence']
        assert evidence['kwargs'] == later and len(evidence['result']['data']) == 1
    assert not (book.root / 'data/state/verification').exists()


@pytest.mark.parametrize('damage', ['raw_same_size', 'index_payload', 'deleted_source'])
def test_real_fingerprint_invalidates_warm_projection_on_damage(book, damage):
    repository = MarketRepository(book.root)
    rows = [{'code': 'SH600000', 'date': DAY, 'purpose': 'events', 'start': DAY,
             'end': DAY, 'complete': True}]
    repository.put('coverage', rows, source(rows, EARLY))
    book.market = MarketDataService(book.root)
    kwargs = {'code': 'SH600000', 'start': DAY, 'end': DAY, 'knowledge_cutoff': EARLY}
    query = {'method': 'event_coverage', 'kwargs': kwargs,
             'result': book.market.event_coverage(**kwargs).as_dict()}
    with sqlite3.connect(book.settings.database) as db:
        db.execute('DELETE FROM daily_nav')
    seed(book, query=query)
    with book.statement_input_review_scope():
        assert review(book)['state'] == 'READY'
        with repository.connection() as db:
            raw = db.execute("SELECT raw_ref FROM observations WHERE kind='coverage'").fetchone()[0]
        path = book.root / raw
        if damage == 'deleted_source':
            path.unlink()
        elif damage == 'raw_same_size':
            stamp = path.stat()
            path.write_bytes(path.read_bytes().replace(b'isolated', b'damaged!'))
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        else:
            with repository.connection(write=True) as db:
                db.execute("UPDATE observations SET payload=replace(payload, 'true', 'false') WHERE kind='coverage'")
        with pytest.raises(LedgerError) as caught:
            review(book)
        assert caught.value.state == 'INTEGRITY_ERROR'


@pytest.mark.parametrize('legacy', [False, True])
def test_workflow_revision_only_writes_keep_ids_and_cas_with_legacy_fallback(settings, legacy):
    seen = []
    ledger = SimpleNamespace(account_state=lambda *a: {'account_revision': 7},
        close_session=lambda account, payload, **kwargs: seen.append((account, payload, kwargs)) or {'state': 'APPLIED'},
        daily_statement=lambda *a: {'session': DAY})
    if not legacy:
        ledger.revision_state = lambda account: {'account_revision': 7}
        ledger.account_state = lambda *a: pytest.fail('revision-only call expanded account_state')
    adapter = LedgerWorkflow(settings, ledger=ledger, market=None, clock=lambda: datetime.fromisoformat(LATE))
    assert adapter.close('S1', DAY)['receipt']['state'] == 'APPLIED'
    assert seen[0][2]['expected_revision'] == 7
    assert seen[0][2]['operation_id'].startswith('workflow:')


def test_published_dividend_conflict_only_reuses_unchanged_recovery(book, monkeypatch):
    from time import monotonic

    from china_stock_sim.application.workflow_due import (
        UNCHANGED_CONFLICT_VERSION,
        WorkflowDueReuse,
    )

    event = {'event_id': 'known', 'code': 'SH600000', 'record_date': DAY,
             'cash_per_share': None, 'conflicts': ['CONFLICT_CASH_PER_SHARE']}
    issue = {'kind': 'EVENT_CONFLICT', 'event_id': 'known', 'details': event['conflicts']}
    result = {'state': 'CONFLICT', 'data': [event], 'issues': [issue]}
    seed(book, revision=2, query={'method': 'events', 'kwargs': {'code': 'SH600000',
         'knowledge_cutoff': EARLY}, 'result': result})
    calls, position, files = [], [1], {'sample': [1, 2, 3, 4, 5]}
    def query(**kw):
        calls.append(kw)
        return SimpleNamespace(as_dict=lambda: deepcopy(result))
    monkeypatch.setattr(book.market, 'events', query, raising=False)
    monkeypatch.setattr(book.market, 'statement_input_dependencies', lambda *a: {
        'state': 'READY', 'fingerprint': 'event-fixture', 'files': dict(files)}, raising=False)
    monkeypatch.setattr(book.market, 'statement_changes', lambda token, **kw: {
        'token': position[0], 'changes': [] if token == position[0] else [('event', 'SH600000', DAY)]},
        raising=False)
    monkeypatch.setattr(book.market, 'statement_dependencies_unchanged', lambda saved: saved == files,
                        raising=False)
    app = WorkflowApplication(book.settings, market=book.market, ledger=book,
                              clock=book._now, test_mode=True)
    app.deadline = monotonic() + 600
    app.scheduled, app.run_id = True, 'statement-test'
    schedule = {'state': 'READY', 'trading_sessions': [DAY], 'completed_session': DAY,
                'planning_target': '2026-11-04'}
    monkeypatch.setattr(book, 'workflow_status', lambda *a, **kw: {
        'simulation_start_session': DAY, 'orders': [], 'statements': [{'session': DAY,
         'accounting_status': 'COMPLETE', 'valuation_status': 'FINAL'}]})
    app.due_reuse = WorkflowDueReuse(app)
    assert app._due('S1', schedule) == []
    proof = json.loads(app.due_reuse._checkpoint('S1').read_bytes())['proof']
    assert proof['version'] == UNCHANGED_CONFLICT_VERSION
    assert app._due('S1', schedule) == []
    app.due_reuse = WorkflowDueReuse(app)
    assert app.due_reuse.confirmed_empty('S1', schedule) and len(calls) == 1
    assert not app.due_reuse.confirmed_empty('S1-LT', schedule)
    files['sample'] = [1, 2, 3, 4, 6]
    assert not app.due_reuse.confirmed_empty('S1', schedule)
    files['sample'] = proof['files']['sample']
    assert app.due_reuse.confirmed_empty('S1', schedule)
    position[0] += 1
    assert not app.due_reuse.confirmed_empty('S1', schedule)
    event['cash_per_share'] = '0.30'
    assert app._due('S1', schedule) == [DAY]
    event['conflicts'] = []
    result.update(state='READY', issues=[])
    assert app._due('S1', schedule) == [DAY]


@pytest.mark.parametrize('fault', ['unknown', 'details', 'missing', 'partial', 'files', 'method'])
def test_uncertain_conflict_cannot_earn_absence_of_work(fault):
    row = {'event_id': 'event', 'conflicts': ['CONFLICT_CASH_PER_SHARE']}
    issue = {'kind': 'EVENT_CONFLICT', 'event_id': 'event', 'details': list(row['conflicts'])}
    result = {'state': 'CONFLICT', 'data': [row], 'issues': [issue]}
    dep = {'state': 'READY', 'files': {'parent': [1, 2, 3, 4, 5]}}
    if fault == 'unknown':
        row['conflicts'] = issue['details'] = ['UNCLASSIFIED']
    elif fault == 'details':
        issue['event_id'] = 'other'
    elif fault == 'files':
        dep['files'] = {}
    elif fault in ('partial', 'missing'):
        result['state'] = fault.upper()
    assert not inputs._unchanged_event_conflict('prices' if fault == 'method' else 'events',
                                                True, result, dep)
