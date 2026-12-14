"""Financial readiness, the required END and the native witness are independent signals."""
import hashlib
import json
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from china_stock_sim.common.policies import policy_digest
from china_stock_sim.ledger.backup_links import identity
from china_stock_sim.readiness import delivery
from china_stock_sim.scheduler.state import capture_generation

DAY, TARGET = '2026-12-04', '2026-12-07'
NOW = datetime.fromisoformat('2026-12-05T21:43:36+08:00')
CAPTURE = 'daily-workflow-' + 'b' * 64
GEN = 'a' * 64
VERSIONS = [['LLM', 167, 336], ['S1', 161, 229], ['S1-LT', 149, 213], ['S4', 15, 34]]


@pytest.fixture
def scope(tmp_path, monkeypatch):
    from china_stock_sim.application.workflow_delivery_evidence import shutdown_dependency_paths
    settings = SimpleNamespace(root=tmp_path, report=tmp_path / 'reports/forward_current/index.html')
    report = settings.report
    report.parent.mkdir(parents=True)
    report.write_text('four account report')
    publication = report.with_name('.publication.json')
    publication.write_text(json.dumps({'files': {'reports/forward_current/index.html': 'example'}}))
    folder = tmp_path / 'data/backups/ledger' / CAPTURE
    folder.mkdir(parents=True)
    (folder / 'capture.json').write_text(json.dumps({'backup_id': CAPTURE, 'versions': VERSIONS}))
    (folder / 'manifest.json').write_text('sealed')
    (folder / 'ledger.sqlite3').write_bytes(b'ledger')
    invocation = ['2026-12-05', 'e' * 32]
    log = tmp_path / 'logs/runtime' / invocation[0] / (invocation[1] + '.jsonl')
    log.parent.mkdir(parents=True)
    log.write_text('recorded normal END')
    current = {'session': DAY, 'deliveries': {CAPTURE: {'versions': VERSIONS}},
               'expected_captures': {CAPTURE: {'versions': VERSIONS}}}
    current['deliveries'][CAPTURE]['verification_receipt'] = {'state': 'READY', 'backup_id': CAPTURE,
        'verification_rules_digest': policy_digest(delivery.validator_sources.sealed_rules())}
    journal = tmp_path / 'data/state/workflow/journal.json'
    journal.parent.mkdir(parents=True)
    journal.write_text('fixture scope')
    run = {'run_id': 'current', 'run_outcome': 'COMPLETE', 'verified_capture_id': CAPTURE, 'invocation': invocation,
           'session': DAY, 'target_session': TARGET, 'delivery_generation': GEN,
           'capture_generation': capture_generation(current, CAPTURE)}
    current['last_necessary_run'] = run
    monkeypatch.setattr(delivery, 'WorkflowJournal', lambda _: SimpleNamespace(read_current=lambda: {'evenings': {TARGET: current}}))
    paths, _ = shutdown_dependency_paths(tmp_path, publication, json.loads(publication.read_text()), current['deliveries'])
    summary = {'session': DAY, 'target_session': TARGET, 'sampled_at': NOW.isoformat(), 'necessary_run_id': 'current',
               'generation': GEN, 'delivery_versions': VERSIONS, 'coverage_complete': True, 'complete': True,
               'pending_count': 0, 'necessary_end_at': '2026-12-05T21:42:30+08:00', 'verified_capture_id': CAPTURE,
               'ready_after': '2026-12-05T21:42:24+08:00', 'run_capture_generation': run['capture_generation'],
               'necessary_end_guard': delivery.end_guard(tmp_path, run),
               'publication_sha256': hashlib.sha256(publication.read_bytes()).hexdigest(),
               'shutdown_dependency_digest': policy_digest({k: identity(p) for k, p in paths.items()})}
    return settings, summary, current, log, folder


@pytest.mark.parametrize('change', ['none', 'missing-end', 'report', 'report-member', 'capture', 'manifest', 'failure-marker',
                                    'end-bytes', 'journal', 'rules-changed', 'wrong-generation', 'future-end', 'older-than-ready'])
def test_first_green_needs_live_target_complete_and_true_required_end_without_native(scope, change):
    settings, row, current, log, folder = scope
    if change == 'missing-end':
        row['necessary_end_at'] = None
    elif change == 'report':
        settings.report.with_name('.publication.json').write_text('{}')
    elif change == 'report-member':
        settings.report.write_text('replacement financial HTML')
    elif change == 'capture':
        current['expected_captures']['additional'] = {'versions': VERSIONS}
    elif change == 'manifest':
        (folder / 'manifest.json').unlink()
    elif change == 'failure-marker':
        (folder / 'failure.json').write_text('{}')
    elif change == 'end-bytes':
        log.write_text('different bytes')
    elif change == 'rules-changed':
        current['deliveries'][CAPTURE]['verification_receipt']['verification_rules_digest'] = 'c' * 64
    elif change == 'journal':
        current['last_necessary_run']['run_id'] = 'another'
    elif change == 'wrong-generation':
        row['generation'] = 'f' * 64
    elif change == 'future-end':
        row['necessary_end_at'] = '2026-12-05T22:00:00+08:00'
    elif change == 'older-than-ready':
        row['necessary_end_at'] = '2026-12-05T21:00:00+08:00'
    view = delivery.prerequisites(settings, DAY, TARGET, NOW, row)
    assert view['shutdown_ready'] is (change == 'none')
    if change != 'none':
        assert view['reason']


def test_unfinished_report_and_unsealed_point_never_use_previous_green(scope):
    settings, row, _, _, _ = scope
    row.update(complete=False, reason='FINANCIAL_OR_REPORT_PENDING', missing=['report:S4'],
               backup_counts={'unsealed': 1}, last_delivered_at='2026-12-04T22:00:20+08:00')
    view = delivery.prerequisites(settings, DAY, TARGET, NOW, row)
    assert view['shutdown_ready'] is False
    assert view['pending_items'] == ['S4 终版报告', '恢复点未封口 1 份']
    assert view['last_delivered_at'] == row['last_delivered_at']


@pytest.mark.parametrize('change', ['target', 'stale', 'future', 'missing'])
def test_read_native_summary_rejects_out_of_scope_stale_future_or_missing(scope, change):
    settings, row, _, _, _ = scope
    folder = settings.root / 'reports/dashboard-snapshots'
    folder.mkdir()
    if change == 'target':
        row['target_session'] = '2026-12-08'
    elif change == 'stale':
        row['sampled_at'] = '2026-12-05T20:00:00+08:00'
    elif change == 'future':
        row['sampled_at'] = '2026-12-05T22:00:00+08:00'
    if change != 'missing':
        (folder / 'native-delivery-context.json').write_text(json.dumps(row))
    assert delivery.current_delivery(settings, DAY, TARGET, NOW)['shutdown_ready'] is False


def test_newer_financial_revision_cannot_reuse_same_day_complete_summary(scope):
    from china_stock_sim.readiness import status
    settings, row, _, _, _ = scope
    accounts = [{'account_id': a, 'account_revision': b, 'report_revision': c, 'ready': True, 'reasons': []}
                for a, b, c in VERSIONS]
    accounts[-1]['report_revision'] += 1
    base = {'state': 'READY', 'sampled_at': NOW.isoformat(), 'business_session': DAY, 'target_session': TARGET,
            'accounts': accounts[:-1], 'strategy_four': accounts[-1]}
    with patch.object(status, '_read_status', return_value=deepcopy(base)), \
         patch('china_stock_sim.runtime.net_display.target_timing', return_value={}), \
         patch.object(delivery, 'current_delivery', return_value={**row, 'shutdown_ready': True}):
        view = status.build_status(settings, NOW)
    assert view['state'] == 'UNKNOWN' and view['financial_ready']
    assert view['reasons'][0]['code'] == 'DELIVERY_VERSIONS_CHANGED'


def _backup_counts(total, unsealed, verified):
    return {'contract': 'CURRENT_ARCHIVE_RECEIPTS', 'total': total, 'unsealed': unsealed,
            'verified': verified, 'verification_rules_digest': policy_digest(delivery.validator_sources.sealed_rules())}


@pytest.mark.parametrize('total,unsealed,verified,pending,expected', [
    (6, 0, 0, 1, ['当期 6 份恢复点均已封口', '仍需 1 份终版恢复点通过当前规则的独立复验', '其余 5 份恢复点的额外独立复验由后台续办']),
    (1, 0, 0, 1, ['当期 1 份恢复点均已封口', '仍需 1 份终版恢复点通过当前规则的独立复验']),
    (7, 0, 4, 1, ['当期 7 份恢复点均已封口', '仍需 1 份终版恢复点通过当前规则的独立复验', '其余 2 份恢复点的额外独立复验由后台续办']),
    (7, 0, 6, 1, ['当期 7 份恢复点均已封口', '仍需 1 份终版恢复点通过当前规则的独立复验']),
    (4, 2, 1, 3, ['当期 4 份恢复点已确认封口 2 份，尚有 2 份封口待确认',
                    '仍需 1 份终版恢复点通过当前规则的独立复验']),
    (4, 2, 1, 2, ['当期 4 份恢复点已确认封口 2 份，尚有 2 份封口待确认',
                    '终版独立复验状态尚待确认']),
])
def test_pending_menu_distinguishes_final_independent_receipt(scope, total, unsealed, verified, pending, expected):
    settings, row, _, _, _ = scope
    row.update(complete=False, coverage_complete=False, reason='BACKUP_DELIVERY_PENDING',
               pending_count=pending, backup_counts=_backup_counts(total, unsealed, verified))
    view = delivery.prerequisites(settings, DAY, TARGET, NOW, row)
    assert view['shutdown_ready'] is False
    assert view['reason'] == 'BACKUP_DELIVERY_PENDING' and view['pending_items'] == expected


@pytest.mark.parametrize('change', ['missing', 'wrong_shape', 'contract', 'rule', 'zero_total', 'boolean',
                                     'noninteger_pending','too_many_pending', 'too_many_verified', 'inconsistent_all_verified'])
def test_unconfirmed_backup_summary_does_not_invent_final_work(scope, change):
    settings, row, _, _, _ = scope
    counts = _backup_counts(6, 0, 0)
    row.update(complete=False, reason='BACKUP_DELIVERY_PENDING', pending_count=1, backup_counts=counts)
    if change == 'missing':
        del row['backup_counts']
    elif change == 'wrong_shape':
        row['backup_counts'] = ['untrusted']
    elif change == 'contract':
        counts['contract'] = 'another'
    elif change == 'rule':
        counts['verification_rules_digest'] = 'a' * 64
    elif change == 'zero_total':
        counts['total'] = 0
    elif change == 'boolean':
        counts['unsealed'] = False
    elif change == 'noninteger_pending':
        row['pending_count'] = True
    elif change == 'too_many_pending':
        row['pending_count'] = 2
    elif change == 'too_many_verified':
        counts['verified'] = 7
    else:
        counts['verified'] = 6
    view = delivery.prerequisites(settings, DAY, TARGET, NOW, row)
    assert view['shutdown_ready'] is False
    assert view['pending_items'] == ['等待核清当期恢复点封口数和终版独立复验状态']


def test_intermediate_checks_can_continue_during_necessary_end_and_after_readiness(scope):
    settings, row, _, _, _ = scope
    row['backup_counts'] = _backup_counts(6, 0, 1)
    pending = delivery.prerequisites(settings, DAY, TARGET, NOW, {**row, 'necessary_end_at': None})
    assert pending['reason'] == 'NECESSARY_END_PENDING'
    assert pending['pending_items'] == [] and not pending['shutdown_ready']
    ready = delivery.prerequisites(settings, DAY, TARGET, NOW, row)
    assert ready['shutdown_ready'] is True and ready['pending_items'] == []


@pytest.mark.parametrize('change', ['none', 'missing_current', 'missing_sample', 'duplicate', 'receipt_scope',
                                     'account_revision', 'report_revision', 'unknown_revision', 'negative_revision',
                                     'stale', 'other_target', 'future', 'wrong_shape'])
def test_public_menu_only_attributes_counts_to_same_four_revisions_and_fresh_sample(scope, change):
    from china_stock_sim.readiness import status
    settings, row, _, _, _ = scope
    row.update(complete=False, coverage_complete=False, reason='BACKUP_DELIVERY_PENDING', pending_count=1,
               backup_counts=_backup_counts(6, 0, 0))
    accounts = [{'account_id': a, 'account_revision': b, 'report_revision': c, 'ready': True, 'reasons': []}
                for a, b, c in VERSIONS]
    if change == 'missing_current':
        accounts.pop(1)
    elif change == 'missing_sample':
        row['delivery_versions'] = row['delivery_versions'][:-1]
    elif change == 'duplicate':
        row['delivery_versions'] = [*row['delivery_versions'][:-1], row['delivery_versions'][0]]
    elif change == 'receipt_scope':
        accounts[-1]['account_id'] = 'S4-OTHER'
    elif change in ('account_revision', 'report_revision'):
        accounts[-1][change] += 1
    elif change == 'unknown_revision':
        accounts[-1]['report_revision'] = None
    elif change == 'negative_revision':
        accounts[-1]['account_revision'] = -1
    elif change == 'stale':
        row['sampled_at'] = '2026-12-05T20:00:00+08:00'
    elif change == 'future':
        row['sampled_at'] = '2026-12-05T22:00:00+08:00'
    elif change == 'other_target':
        row['target_session'] = '2026-12-08'
    folder = settings.root / 'reports/dashboard-snapshots'
    folder.mkdir()
    (folder / 'native-delivery-context.json').write_text(json.dumps([] if change == 'wrong_shape' else row))
    financial = {'state': 'READY', 'sampled_at': NOW.isoformat(), 'business_session': DAY, 'target_session': TARGET,
                 'accounts': accounts[:-1], 'strategy_four': accounts[-1]}
    with patch.object(status, '_read_status', return_value=financial), \
         patch('china_stock_sim.runtime.net_display.target_timing', return_value={}):
        view = status.build_status(settings, NOW)
    code, message = view['reasons'][0]['code'], view['reasons'][0]['message']
    assert view['state'] == ('WAITING' if change == 'none' else 'UNKNOWN')
    assert view['financial_ready'] and not view.get('shutdown_generation')
    assert ('6 份恢复点均已封口' in message) is (change == 'none')
    if change in ('account_revision', 'report_revision', 'receipt_scope'):
        assert code == 'DELIVERY_VERSIONS_CHANGED' and '上次样本' in message
    elif change not in ('none', 'wrong_shape'):
        assert code == 'DELIVERY_EVIDENCE_UNAVAILABLE' and ('样本' in message or '证据' in message)


def test_previous_revision_pending_end_cannot_identify_current_obligation(scope):
    from china_stock_sim.readiness import status
    settings, row, _, _, _ = scope
    accounts = [{'account_id': a, 'account_revision': b + 1, 'report_revision': c, 'ready': True, 'reasons': []}
                for a, b, c in VERSIONS]
    financial = {'state': 'READY', 'sampled_at': NOW.isoformat(), 'business_session': DAY, 'target_session': TARGET,
                 'accounts': accounts[:-1], 'strategy_four': accounts[-1]}
    with patch.object(status, '_read_status', return_value=financial), \
         patch('china_stock_sim.runtime.net_display.target_timing', return_value={}), \
         patch.object(delivery, 'current_delivery', return_value={**row, 'shutdown_ready': False,
                                                                  'reason': 'NECESSARY_END_PENDING'}):
        view = status.build_status(settings, NOW)
    assert view['state'] == 'UNKNOWN' and view['reasons'][0]['code'] == 'DELIVERY_VERSIONS_CHANGED'
