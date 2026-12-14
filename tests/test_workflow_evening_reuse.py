"""Same-input checks for scheduled event and recovery reuse."""

import json
import re
import shutil
from datetime import datetime, timedelta
from time import monotonic

import pytest
from execution_fixtures import CODES, FIRST, advance, execution_book, set_pool, set_quote
from test_execution_integration import freeze
from test_market_update import FakeSource, clock, collect, market_root, request
from test_project_completion_audit import completed_workflow
from test_strategy_acceptance import ControlledModel, response, strategy_world, synchronous_caller

from china_stock_sim.application.strategy import StrategyApplication
from china_stock_sim.application.workflow import WorkflowApplication
from china_stock_sim.application.workflow_due import WorkflowDueReuse
from china_stock_sim.config import load_settings
from china_stock_sim.ledger import LedgerService
from china_stock_sim.ledger.statement_inputs import _review_index
from china_stock_sim.ledger.store import read_snapshot
from china_stock_sim.market.contracts import PendingEventRange
from china_stock_sim.market.repository import MarketRepository
from china_stock_sim.market.statement_changes import install
from china_stock_sim.market.storage import digest
from china_stock_sim.market.update import MarketUpdater
from china_stock_sim.models.settings import ModelSettings
from china_stock_sim.readiness.status import build_status

assert clock and market_root and execution_book and strategy_world


class Distributions(FakeSource):
    def fetch(self, query, params):
        if query not in {'events', 'dividends'}:
            return super().fetch(query, params)
        self.calls.append((self.provider_id, query, dict(params)))
        return {'provider': self.provider_id, 'adapter_version': self.adapter_version,
                'fetched_at': self.clock().isoformat(), 'rows': [],
                'fields': ['code', 'dividOperateDate', 'dividCashPsBeforeTax']}


def collection_result(result):
    return {name: result[name] for name in ('state', 'securities', 'indices', 'issues',
                                           'event_conflicts')}


@pytest.mark.parametrize('cross_midnight', [False, True])
def test_scheduled_equities_reuse_exact_groups(market_root, clock, monkeypatch, cross_midnight):
    calls = []
    providers = {name: Distributions(name, clock, calls) for name in ('baostock', 'eastmoney')}
    wanted = request(include_events=True, pending_event_ranges=(
        PendingEventRange('SH600000', '2025-11-19', '2026-04-29'),))
    collect(market_root, providers, clock, wanted)
    repository = MarketRepository(market_root)
    assert install(repository)['state'] == 'APPLIED'
    options = {'reuse_business_session': True}
    original = MarketUpdater._events
    normalized = []

    def count(self, code, sessions):
        normalized.append((code, sessions))
        return original(self, code, sessions)

    monkeypatch.setattr(MarketUpdater, '_events', count)
    cold = collect(market_root, providers, clock, wanted, **options)
    assert cold['state'] == 'COMPLETE', cold
    assert cold['event_collection_reuse_hits'] == 0
    assert len(normalized) == 2
    exact = repository.select('coverage', code='SH600000', verify=False, latest=False)
    if cross_midnight:
        clock.now = datetime.fromisoformat(wanted.as_of + 'T23:59:00+08:00') + timedelta(minutes=31)
    previous_calls = list(calls)
    warm = collect(market_root, providers, clock, wanted, **options)
    assert calls[len(previous_calls):] == ([('baostock', 'securities', {})] if cross_midnight else [])
    assert warm['event_collection_reuse_hits'] == 2
    assert collection_result(cold) == collection_result(warm)
    assert len(normalized) == 2
    assert repository.select('coverage', code='SH600000', verify=False, latest=False) == exact
    changed = request(include_events=True, pending_event_ranges=(
        PendingEventRange('SH600000', '2025-11-20', '2026-04-29'),))
    result = collect(market_root, providers, clock, changed, **options)
    assert result['event_collection_reuse_hits'] == 0
    assert result['state'] == 'COMPLETE'
    assert len(repository.select('coverage', code='SH600000', verify=False, latest=False)) == len(exact) + 1


def test_scheduled_equities_success_does_not_hide_server_cooldown(market_root, clock):
    calls = []
    providers = {name: Distributions(name, clock, calls) for name in ('baostock', 'eastmoney')}
    wanted = request(include_events=True)
    collect(market_root, providers, clock, wanted)
    repository = MarketRepository(market_root)
    assert install(repository)['state'] == 'APPLIED'
    options = {'reuse_business_session': True}
    collect(market_root, providers, clock, wanted, **options)
    assert collect(market_root, providers, clock, wanted, **options)['event_collection_reuse_hits'] == 1

    identity = {'source': 'eastmoney', 'adapter': 'fixture-1', 'query': 'events',
                'params': {'code': 'SH600000'}}
    key = digest(identity)
    previous = repository.request_state(key)
    retry = clock() + timedelta(minutes=15)
    repository.save_state('requests', key, {**previous, 'state': 'FAILED',
                                           'server_retry_at': retry.isoformat()})
    result = collect(market_root, providers, clock, wanted, **options)
    assert result['state'] == 'PARTIAL'
    assert result['event_collection_reuse_hits'] == 0
    assert any(row.get('origin') == 'server' for row in result['issues'])


def test_empty_due_reuses_only_current_full_comparison(execution_book, monkeypatch):
    book = execution_book
    app = completed_workflow(book)
    assert install(book.market.repository)['state'] == 'APPLIED'
    app.deadline = monotonic() + 3600
    app.observing = False
    app.due_reuse = WorkflowDueReuse(app)
    baseline = book.statement_input_changes
    calls = []

    def count(*args, **kwargs):
        calls.append(args)
        return baseline(*args, **kwargs)

    monkeypatch.setattr(book, 'statement_input_changes', count)
    schedule = app._schedule()
    assert not app._due('LLM', schedule)
    assert not app._due('LLM', schedule)
    assert not app._due('LLM', schedule)
    assert len(calls) == 1
    assert app.due_reuse.hits == 2

    advance(book, '2026-11-03', at='21:00:00')
    set_quote(book, CODES[0], '2026-11-02', price='11.00', preclose='10.00',
              fetched=book._now().isoformat())
    due = app._due('LLM', schedule)
    assert due[0] == '2026-11-02'
    assert due == app._calculate_due('LLM', schedule)
    assert len(calls) == 3
    assert app.due_reuse.hits == 2

    app.due_reuse.invalidate()
    app.deadline = monotonic()
    app.observing = True
    monkeypatch.setattr(app, '_observe', lambda phase, fn, **kwargs: fn())
    assert not app._due('LLM', schedule)
    assert not app.due_reuse.empty
    assert len(calls) == 3


def projection(html):
    match = re.search(r'id="report-data"[^>]*>(.*?)</script>', html, re.S)
    assert match
    def payload(pairs):
        # Each isolated run creates different inode and nanosecond stamps for its
        # own new evidence files. All logical paths, contents and digests remain.
        return {key: value for key, value in pairs if key != 'file_identity'}

    return json.loads(match[1], object_pairs_hook=payload)


def test_same_input_three_account_outputs(strategy_world, tmp_path, monkeypatch):
    seed, _, _ = strategy_world
    try:
        from china_stock_sim.publishing.sync import LocalTransport, sync_dashboard
    except ImportError:
        LocalTransport = None
    else:
        from test_static_publishing import configure, render
    accounts = ('LLM', 'S1', 'S1-LT')
    for account in accounts:
        freeze(seed, account=account)
    assert install(seed.market.repository)['state'] == 'APPLIED'
    now = datetime.fromisoformat(FIRST + 'T21:00:00+08:00')
    target = '2026-11-02'
    set_pool(seed, FIRST, target, CODES)
    results = []

    for optimized in (False, True):
        root = tmp_path / ('optimized' if optimized else 'full-recovery')
        shutil.copytree(seed.root, root)
        settings = load_settings(root)
        settings.raw['schedule']['enabled'] = True
        settings.raw['execution']['enabled'] = True
        for config in settings.raw['strategies'].values():
            config['enabled'] = True
        book = LedgerService(settings, clock=lambda: now, test_mode=True)
        model = ControlledModel([response(target, intents=[])])
        app = WorkflowApplication(settings, ledger=book, market=book.market,
                                  clock=lambda: now, test_mode=True)
        app.strategy = StrategyApplication(settings, ledger=book, market=book.market,
            clock=lambda: now, test_mode=True, model_client=model,
            model_settings=ModelSettings('openai_compatible', 'isolated-model',
                'https://isolated.invalid/v1', 'isolated-fixture-credential', 120, 2048, 0.0, {}),
            model_caller=synchronous_caller)
        with monkeypatch.context() as patch:
            if not optimized:
                patch.setattr(WorkflowDueReuse, 'check', lambda _, a, s: app._calculate_due(a, s))
            first = app.run(scheduled=True)
            assert first['state'] == 'COMPLETE', first
            second = app.run(scheduled=True)
            assert second['state'] == 'COMPLETE', second
        assert bool(second['empty_due_reuse_hits']) == optimized, second
        assert len(model.calls) == 1

        status = build_status(settings, now=now)
        assert status['state'] == 'READY', status
        cloud_report = None
        if LocalTransport is not None:
            dest = configure(root, directory=tmp_path / (root.name + '-remote'))
            transport = LocalTransport(dest)
            sampled = {'sampled_at': now.isoformat(), 'nodes': [], 'summary': {'state': 'COMPLETE'}}
            cloud = sync_dashboard(root, now=now, status=sampled, render_fn=render,
                                   transport=transport, scheduled=True)
            assert cloud['state'] == 'COMPLETE', cloud
            retry = sync_dashboard(root, now=now, status=sampled, render_fn=render,
                                   transport=transport, scheduled=True)
            assert not retry['changed'], retry
            manifest = transport.current_manifest()
            release = dest / 'current'
            cloud_report = (projection((release / 'trading.html').read_text()), manifest['scheduled_for'])
        backups = sorted(p.name for p in (root / 'data/backups/ledger').iterdir()
                         if p.is_dir() and (p / 'manifest.json').is_file())
        assert len(backups) == 1
        assert book.verify_backup(backups[0])['state'] == 'READY'
        restored_root = root / 'restored'
        assert book.restore_backup(backups[0], restored_root)['state'].startswith('RESTORED')
        restored = read_snapshot(load_settings(restored_root))
        local = projection(settings.report.read_text())
        results.append({
            'ledger': {account: {name: view[name] for name in ('account', 'lots', 'orders',
                'fills', 'statements', 'entitlements', 'cash_entries', 'account_revision',
                'report_revision')} for account in accounts
                for view in (book.report_snapshot(account),)},
            'current_plans': {account: book.get_plan(account, target_session=target)
                              for account in accounts},
            'model_attempts': len(model.calls),
            'local_report': local,
            'csv': {path.name: path.read_bytes() for path in settings.report.parent.glob('*.csv')},
            'cloud_report': cloud_report,
            'backup': restored,
            'readiness': [(row['account_id'], row['ready']) for row in status['accounts']],
        })

    assert results[0].keys() == results[1].keys()
    for field in results[0]:
        assert results[0][field] == results[1][field], field


def test_scheduled_equities_recovers_older_adapter_and_rechecks_replaced_source(market_root, clock):
    calls = []
    providers = {name: Distributions(name, clock, calls) for name in ('baostock', 'eastmoney')}
    wanted = request(include_events=True)
    repository = MarketRepository(market_root)
    collect(market_root, providers, clock, wanted)
    assert install(repository)['state'] == 'APPLIED'
    options = {'reuse_business_session': True}
    collect(market_root, providers, clock, wanted, **options)
    assert collect(market_root, providers, clock, wanted, **options)['event_collection_reuse_hits'] == 1
    legacy = {'source': 'eastmoney', 'adapter': 'old-fixture', 'query': 'events',
              'params': {'code': 'SH600000'}}
    repository.save_state('requests', digest(legacy), {'identity': legacy, 'state': 'RUNNING'})
    resumed = collect(market_root, providers, clock, wanted, **options)
    assert resumed['event_collection_reuse_hits'] == 0
    assert resumed['state'] == 'COMPLETE'
    assert repository.request_state(digest(legacy))['state'] == 'SUPERSEDED'
    assert collect(market_root, providers, clock, wanted, **options)['event_collection_reuse_hits'] == 1

    current = {**legacy, 'adapter': 'fixture-1'}
    ref = repository.request_state(digest(current))['raw_reference']
    path = market_root / ref
    original = path.read_bytes()
    path.write_bytes(b'corrupt')
    try:
        with pytest.raises(ValueError, match='原始对象损坏'):
            collect(market_root, providers, clock, wanted, **options)
    finally:
        path.write_bytes(original)
    # Same bytes restored through another file identity still require a full check.
    next_run = collect(market_root, providers, clock, wanted, **options)
    assert next_run['state'] == 'COMPLETE'
    assert next_run['event_collection_reuse_hits'] == 0


def test_empty_due_rechecks_visibility_revision_and_interrupted_scope(execution_book, monkeypatch):
    book = execution_book
    app = completed_workflow(book)
    assert install(book.market.repository)['state'] == 'APPLIED'
    app.deadline = monotonic() + 3600
    app.due_reuse = WorkflowDueReuse(app)
    advance(book, '2026-11-03', at='20:10:00')
    future = (book._now() + timedelta(minutes=5)).isoformat()
    set_quote(book, CODES[0], '2026-11-02', price='11.00', preclose='10.00', fetched=future)
    schedule = app._schedule()
    assert not app._due('LLM', schedule)
    assert not app._due('LLM', schedule)
    assert app.due_reuse.hits == 1
    advance(book, '2026-11-03', at='20:16:00')
    assert app._due('LLM', schedule)[0] == '2026-11-02'
    assert app.due_reuse.hits == 1
    assert 'LLM' not in app.due_reuse.empty

    assert not app._due('S1', schedule)
    previous = book.workflow_due_guard('S1')
    revision = book.revision_state('S1')['account_revision']
    assert book.record_step_result('S1', {
        'step': 'same-output-guard', 'effective_date': '2026-11-03', 'status': 'SUCCEEDED'},
        operation_id='isolated-report-change', expected_revision=revision)['state'] == 'APPLIED'
    assert book.workflow_due_guard('S1') != previous
    assert not app._due('S1', schedule)
    assert app.due_reuse.hits == 1

    app.due_reuse = WorkflowDueReuse(app)
    assert not app._due('S1', schedule)
    assert app.due_reuse.hits == 0
    index = _review_index(book.root, 'S1')
    index.parent.mkdir(parents=True, exist_ok=True)
    index.write_text('{}')
    assert not app._due('S1', schedule)
    assert app.due_reuse.hits == 0
    original = book.market.statement_changes
    monkeypatch.setattr(book.market, 'statement_changes', lambda *a, **k: None)
    assert not app._due('S1', schedule)
    assert not app.due_reuse.empty
    monkeypatch.setattr(book.market, 'statement_changes', original)


@pytest.mark.parametrize(('before', 'after'), [
    ('2026-11-04T08:59:59+08:00', '2026-11-04T09:00:00+08:00'),
    ('2026-11-04T18:09:59+08:00', '2026-11-04T18:10:00+08:00'),
    ('2026-11-03T23:59:59+08:00', '2026-11-04T00:00:00+08:00'),
    ('2026-11-03T21:00:00+08:00', '2026-11-03T20:59:59+08:00'),
])
def test_due_guard_checks_time_boundaries(execution_book, before, after):
    book = execution_book
    app = completed_workflow(book)
    assert install(book.market.repository)['state'] == 'APPLIED'
    app.deadline = monotonic() + 3600
    app.due_reuse = WorkflowDueReuse(app)
    schedule = app._schedule()
    book.test_now[0] = datetime.fromisoformat(before)
    assert not app._due('LLM', schedule)
    assert not app._due('LLM', schedule)
    assert app.due_reuse.hits == 1
    book.test_now[0] = datetime.fromisoformat(after)
    assert not app._due('LLM', schedule)
    assert app.due_reuse.hits == 1
