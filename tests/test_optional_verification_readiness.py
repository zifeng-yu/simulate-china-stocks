import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from china_stock_sim.readiness import archive_tail, probe, status

DAY, TARGET = '2026-12-04', '2026-12-07'
NOW = datetime.fromisoformat('2026-12-06T08:55:01+08:00')
WHEN = '2026-12-06T08:54:01+08:00'
RUN, INV, PARENT, LEAF = ('a' * 32, 'b' * 32, 'c' * 32, 'd' * 32)
FINAL, OTHER = ('daily-workflow-' + c * 64 for c in ('e', 'f'))
GEN = 'a' * 64
VERSIONS = [[a, 2, 2] for a in ('LLM', 'S1', 'S1-LT', 'S4')]


@pytest.mark.parametrize('change', [
    'none', 'calendar_complete', 'outer_end', 'mixed', 'other_child', 'gap', 'duplicate_start', 'future',
    'different_pid', 'different_birth', 'different_run', 'different_day', 'different_target',
    'wrong_parent', 'not_sealed', 'not_planned', 'mismatched_capture', 'necessary', 'duplicate_target',
    'mixed_journal', 'open_finance', 'later_finance', 'wrong_end', 'bad_generation', 'unreadable', 'link', 'clipped',
])
def test_bounded_official_stage_and_unique_sealed_nonfinal_member(tmp_path, change):
    header = {'event': 'START', 'task': 'workflow', 'invocation_id': INV, 'pid': 42, 'process_birth': 'birth',
              'sequence': 1, 'recorded_at': WHEN}
    meta = {'invocation': ['2026-12-06', INV], 'process_birth': 'birth', 'business_session': DAY, 'target_session': TARGET}
    attempt = {'pid': 42, 'started_at': WHEN, 'metadata': meta}
    latest = {'phase': 'strategy_four', 'state': 'COMPLETE', 'recorded_at': WHEN, 'session': DAY, 'target_session': TARGET}
    old_versions = [[a, 1, 1] for a, _, _ in VERSIONS]
    items = {FINAL: {'versions': VERSIONS}, OTHER: {'versions': old_versions}}
    necessary = {'session': DAY, 'target_session': TARGET, 'run_outcome': 'COMPLETE',
                 'verified_capture_id': FINAL, 'delivery_generation': GEN}
    scope = {'session': DAY, 'last_necessary_run': necessary, 'expected_captures': items,
             'deliveries': {k: {**v, 'sealed_at': WHEN} for k, v in items.items()}}
    raw = {'current': RUN, 'evenings': {TARGET: scope}}
    common = {'task': 'workflow', 'invocation_id': INV, 'recorded_at': WHEN, 'event': 'STAGE_START',
              'session': DAY, 'run_id': RUN, 'backup_id': OTHER}
    parent = {**common, 'sequence': 2, 'stage_id': PARENT, 'stage': 'backup.verify_delivery'}
    part = {**common, 'sequence': 3, 'stage_id': LEAF, 'parent_stage_id': PARENT, 'stage': 'backup.verify.strategy'}
    rows = [header, parent, part]
    if change == 'calendar_complete':
        latest['phase'] = 'calendar'
    elif change == 'mixed':
        rows.append({**part, 'sequence': 4, 'stage': 'workflow.execution'})
    elif change == 'outer_end':
        rows.append({**parent, 'sequence': 4, 'event': 'STAGE_END'})
    elif change == 'other_child':
        part['backup_id'] = FINAL
    elif change == 'gap':
        part['sequence'] = 6
    elif change == 'duplicate_start':
        rows.append({**part, 'sequence': 4})
    elif change == 'future':
        part['recorded_at'] = '2026-12-06T09:00:00+08:00'
    elif change == 'different_pid':
        header['pid'] += 1
    elif change == 'different_birth':
        header['process_birth'] = 'another process'
    elif change == 'different_run':
        part['run_id'] = '9' * 32
    elif change == 'different_day':
        parent['session'] = TARGET
    elif change == 'different_target':
        meta['target_session'] = DAY
    elif change == 'wrong_parent':
        part['parent_stage_id'] = LEAF
    elif change == 'not_sealed':
        del scope['deliveries'][OTHER]['sealed_at']
    elif change == 'not_planned':
        del items[OTHER]
    elif change == 'mismatched_capture':
        scope['deliveries'][OTHER]['versions'] = VERSIONS
    elif change == 'necessary':
        parent['backup_id'] = part['backup_id'] = FINAL
    elif change == 'duplicate_target':
        raw['evenings'][DAY] = scope
    elif change == 'mixed_journal':
        latest['state'] = 'RUNNING'
    elif change == 'open_finance':
        attempt['phases'] = [{'phase': 'execution', 'state': 'RUNNING'}]
    elif change == 'later_finance':
        latest['phase'] = 'recovery'
    elif change == 'wrong_end':
        necessary['target_session'] = DAY
    elif change == 'bad_generation':
        necessary['delivery_generation'] = 'previous'
    log = tmp_path / 'logs/runtime/2026-12-06' / (INV + '.jsonl')
    log.parent.mkdir(parents=True)
    data = b''.join(json.dumps(r).encode() + b'\n' for r in rows)
    if change == 'clipped':
        data = data[:-1]
    if change == 'unreadable':
        data += b'?\n'
    log.write_bytes(data)
    if change == 'link':
        moved = log.with_name('other-file')
        log.rename(moved)
        log.symlink_to(moved)
    result = archive_tail.optional_verification(SimpleNamespace(root=tmp_path), raw, attempt, latest, DAY, TARGET, NOW)
    assert bool(result) is (change in ('none', 'calendar_complete'))
    if result:
        assert (result['backup_id'], result['run_id'], result['generation']) == (OTHER, RUN, GEN)


@pytest.mark.parametrize('held,expected', [('only_writer', 'READY'), ('no_writer', 'WORKING'), ('finance', 'WORKING'),
    ('market', 'WORKING'), ('unknown_owner', 'UNKNOWN'), ('wrong_birth', 'UNKNOWN'), ('maintenance', 'UNKNOWN')])
def test_audit_never_excuses_financial_locks_or_unknown_owner(held, expected):
    journal = {'state': 'WORKING', 'pid': 42, 'birth': 'birth', 'tail_safe': False, 'optional_archive': {'generation': GEN}}
    owner = {'state': 'HELD', 'owner': 42, 'owner_metadata': {'pid': 42, 'process_birth': 'birth'}}
    locks = {'writer': owner, 'market': {'state': 'FREE'}, 'ledger-write': {'state': 'FREE'}}
    if held == 'no_writer':
        owner['state'] = 'FREE'
    elif held == 'finance':
        locks['ledger-write']['state'] = 'HELD'
    elif held == 'market':
        locks['market']['state'] = 'HELD'
    elif held == 'unknown_owner':
        owner['owner'] = None
    elif held == 'wrong_birth':
        owner['owner_metadata']['process_birth'] = 'other'
    assert probe.operational(journal, locks, {'active': held == 'maintenance'})['state'] == expected


@pytest.mark.parametrize('condition', ['current', 'other_generation', 'missing_necessary_end', 'unsealed',
                                       'changed_dependency', 'changed_finance'])
def test_public_readiness_accepts_only_same_independent_closure(tmp_path, monkeypatch, condition):
    from china_stock_sim.readiness import delivery
    rows = [{'account_id': a, 'account_revision': n, 'report_revision': r} for a, n, r in VERSIONS]
    sampled = {'state': 'READY', '_archive_generation': GEN, 'accounts': rows[:3], 'strategy_four': rows[3],
               'business_session': DAY, 'target_session': TARGET, 'sampled_at': NOW.isoformat()}
    closure = {'generation': GEN, 'shutdown_ready': True, 'delivery_versions': VERSIONS}
    if condition == 'other_generation':
        closure['generation'] = '0' * 64
    elif condition == 'changed_finance':
        rows[0]['report_revision'] += 1
    elif condition not in ('current', 'other_generation'):
        closure.update(shutdown_ready=False, reason={'unsealed': 'BACKUP_DELIVERY_PENDING',
                       'missing_necessary_end': 'NECESSARY_END_PENDING',
                       'changed_dependency': 'DELIVERY_DEPENDENCIES_CHANGED'}[condition])
    monkeypatch.setattr(status, '_read_status', lambda *args: sampled)
    monkeypatch.setattr(delivery, 'current_delivery', lambda *args: closure)
    value = status.build_status(SimpleNamespace(root=tmp_path))
    assert (value['state'] == 'READY') is (condition == 'current')
    assert (value.get('shutdown_generation') == GEN) is (condition == 'current')
    if condition == 'current':
        assert not value.get('reasons')
        assert '后台正在复验其他已封口恢复点' in value['optional_work'][0]
    else:
        assert not value.get('optional_work')


@pytest.mark.parametrize('change', ['stable', 'different_activity', 'missing_plan', 'financial_writer', 'market_writer'])
def test_double_sample_requires_same_stage_and_four_verified_plans(tmp_path, monkeypatch, change):
    from copy import deepcopy

    from china_stock_sim.readiness import delivery

    ids = [('LLM', 'LLM-Daily'), ('S1', 'S1'), ('S1-LT', 'S1-LT')]
    settings = SimpleNamespace(root=tmp_path, accounts=[SimpleNamespace(id=a, strategy=s) for a, s in ids],
                               raw={'schedule': {}})
    monkeypatch.setattr(status, 'options', lambda settings: ['S4'])
    monkeypatch.setattr(status, 'read_calendar', lambda *args, **kw: SimpleNamespace(ready=True, data=[]))
    monkeypatch.setattr(status, 'calendar_window', lambda *args, **kw:
                        {'business_session': DAY, 'target_session': TARGET, 'daytime': False})
    monkeypatch.setattr(status, 'dependencies_current', lambda *args: True)
    accounts = [{'account_id': a, 'account_revision': n, 'report_revision': r, 'state': 'READY', 'reasons': [],
                 'plan': {'status': 'EMPTY'}} for a, n, r in VERSIONS]
    if change == 'missing_plan':
        accounts[-1]['plan'] = {}
    monkeypatch.setattr(status, 'read_facts', lambda *args, **kw: {'fingerprint': 'same', 'accounts': deepcopy(accounts)})
    monkeypatch.setattr(probe, 'market_version', lambda *args, **kw: {'primary_latest_at': NOW, 'latest_at': NOW})
    journal = {'pid': 42, 'birth': 'birth', 'state': 'WORKING', 'tail_safe': False, 'phase': 'calendar',
               'reviews': {a: NOW for a, _, _ in VERSIONS}, 'archive_target': TARGET,
               'optional_archive': {'sequence': 9, 'generation': GEN}}
    later = deepcopy(journal)
    if change == 'different_activity':
        later['optional_archive']['sequence'] += 1
    samples = iter((journal, later))
    monkeypatch.setattr(probe, 'journal_facts', lambda *args, **kw: next(samples))
    monkeypatch.setattr(probe, 'maintenance', lambda settings: {'active': False})
    locks = {'writer': {'state': 'HELD', 'owner': 42, 'owner_metadata': {'pid': 42, 'process_birth': 'birth'}},
             'market': {'state': 'FREE'}, 'ledger-write': {'state': 'FREE'}}
    if change == 'financial_writer':
        locks['ledger-write']['state'] = 'HELD'
    elif change == 'market_writer':
        locks['market']['state'] = 'HELD'
    monkeypatch.setattr(probe, 'locks', lambda settings: locks)
    monkeypatch.setattr(delivery, 'current_delivery', lambda *args: {
        'shutdown_ready': True, 'delivery_versions': VERSIONS, 'generation': GEN})
    value = status.build_status(settings, NOW)
    assert (value['state'] == 'READY') is (change == 'stable')
    assert (value.get('shutdown_generation') == GEN) is (change == 'stable')
    if change == 'different_activity':
        assert value['reasons'][0]['code'] == 'INPUT_CHANGED_DURING_PROBE'
