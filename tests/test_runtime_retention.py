"""Retention acceptance operates on isolated logs and archives, never production data."""

import argparse
import gzip
import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from test_runtime_identity import identity_root

from china_stock_sim.runtime import archive, cli, history, identity, retention

assert identity_root
DAY = '2026-01-01'
NOW = datetime.fromisoformat('2026-02-01T12:00:00+08:00')
INVOCATION = 'a' * 32


def snapshot(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob('*') if p.is_file() and not p.is_symlink()}


def log(root, *, day=DAY, invocation=INVOCATION, state='COMPLETE', closed=True):
    common = {'schema_version': 1, 'invocation_id': invocation, 'task': 'homepage',
              'recorded_at': day + 'T12:00:00+08:00'}
    rows = [{**common, 'event': 'START', 'sequence': 1, 'pid': 123, 'process_birth': 'BIRTH',
             'identity': identity.capture_identity(root)}]
    if closed:
        rows.append({**common, 'event': 'END', 'sequence': 2, 'result_state': state,
                     'exit_code': 0 if state == 'COMPLETE' else 2})
    path = root / f'logs/runtime/{day}/{invocation}.jsonl'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b''.join(identity.encode(row) for row in rows))
    return path


def package(root, monkeypatch, day=DAY):
    monkeypatch.setattr(archive, '_now', lambda: datetime.fromisoformat(day + 'T14:00:00+08:00'))
    result = archive.archive_runtime(root, date=day)
    assert result['state'] in {'COMPLETE', 'PARTIAL'}
    return result


def plan(root, **kwargs):
    return retention.plan_retention(root, now=NOW, reference_inventory_complete=True, **kwargs)


def apply(root, result, **kwargs):
    return retention.apply_retention(root, expected_plan=result['plan_id'], now=NOW,
                                    reference_inventory_complete=True, **kwargs)


def test_dry_run_needs_complete_protection_and_is_zero_write(identity_root, monkeypatch):
    root = identity_root
    log(root)
    package(root, monkeypatch)
    before = snapshot(root)
    assert retention.plan_retention(root, now=NOW)['reason'] == 'PROTECTION_INVENTORY_REQUIRED'
    assert retention.maintenance_due(root, now=NOW)['state'] == 'WAITING'
    result = plan(root)
    assert result['state'] == 'READY' and len(result['candidates']) == 1
    assert snapshot(root) == before


@pytest.mark.parametrize('age,expected', [(29, 0), (30, 1), (31, 1)])
def test_raw_thirty_day_boundary_requires_exact_verified_archive(identity_root, monkeypatch, age, expected):
    root = identity_root
    day = (NOW - timedelta(days=age)).date().isoformat()
    raw = log(root, day=day)
    assert not plan(root)['candidates']
    package(root, monkeypatch, day)
    result = plan(root)
    assert len(result['candidates']) == expected
    if expected:
        assert apply(root, result)['state'] == 'COMPLETE'
        assert not raw.exists()
        after = snapshot(root)
        assert apply(root, result)['state'] == 'UNCHANGED'
        assert snapshot(root) == after


@pytest.mark.parametrize('age,expected', [(179, 0), (180, 2), (181, 2)])
def test_archive_expiry_is_separate_and_keeps_identity_objects(identity_root, monkeypatch, age, expected):
    root = identity_root
    day = (NOW - timedelta(days=age)).date().isoformat()
    log(root, day=day)
    bundled = package(root, monkeypatch, day)
    first = plan(root)
    assert {c['kind'] for c in first['candidates']} == {'RAW_LOG'}
    assert apply(root, first)['state'] == 'COMPLETE'
    second = plan(root)
    assert len(second['candidates']) == expected
    before = {k: v for k, v in snapshot(root).items() if k.startswith('data/normalized/')}
    if expected:
        assert apply(root, second)['state'] == 'COMPLETE'
        assert not (root / bundled['archive_path']).exists()
    assert all(snapshot(root)[k] == v for k, v in before.items())


def test_financial_or_sealed_reference_protects_raw_and_archive(identity_root, monkeypatch):
    root = identity_root
    raw = log(root)
    package(root, monkeypatch)
    reference = {'path': str(raw.relative_to(root)), 'sha256': hashlib.sha256(raw.read_bytes()).hexdigest(),
                 'reason': 'SEALED_RECEIPT'}
    result = plan(root, protected_references=[reference])
    assert not result['candidates']
    assert len(result['protected']) == 2
    assert all('REFERENCED_EVIDENCE' in r['reasons'] for r in result['protected'])


@pytest.mark.parametrize('process', [{'state': 'ALIVE', 'birth': 'BIRTH'}, {'state': 'DEAD'},
                                    {'state': 'ALIVE', 'birth': 'REUSED'}, {'state': 'UNKNOWN'}])
def test_unclosed_alive_interrupted_or_unknown_logs_are_protected(identity_root, monkeypatch, process):
    root = identity_root
    log(root, closed=False)
    package(root, monkeypatch)
    result = plan(root, process_probe=lambda pid: process)
    assert not result['candidates']
    assert result['protected']


def test_failure_needs_explicit_hash_bound_resolution_not_later_success(identity_root, monkeypatch):
    root = identity_root
    log(root, state='FAILED')
    log(root, invocation='b' * 32)
    package(root, monkeypatch)
    before = plan(root)
    assert len(before['candidates']) == 1 and before['candidates'][0]['path'].endswith('b' * 32 + '.jsonl')
    proof = root / 'resolved.json'
    proof.write_text(json.dumps({'state': 'RESOLVED', 'invocation_id': INVOCATION}))
    resolution = {'path': 'resolved.json', 'sha256': hashlib.sha256(proof.read_bytes()).hexdigest(),
                  'invocation_id': INVOCATION}
    result = plan(root, resolved_failures=[resolution])
    assert len(result['candidates']) == 2
    assert apply(root, result, resolved_failures=[resolution])['state'] == 'COMPLETE'


def test_stale_plan_or_archive_damage_never_deletes(identity_root, monkeypatch):
    root = identity_root
    raw = log(root)
    bundled = package(root, monkeypatch)
    result = plan(root)
    raw.write_bytes(raw.read_bytes() + b'\n')
    assert apply(root, result)['state'] == 'REJECTED'
    assert raw.exists()
    (root / bundled['archive_path']).write_bytes(b'CORRUPT')
    assert plan(root)['state'] == 'WAITING'
    assert raw.exists()


def test_apply_resumes_durable_unlink_intent_after_interruption(identity_root, monkeypatch):
    root = identity_root
    raw = log(root)
    package(root, monkeypatch)
    result = plan(root)
    original = retention._atomic
    count = 0

    def interrupt(root, name, value):
        nonlocal count
        count += 1
        if count == 2:
            raise KeyboardInterrupt()
        return original(root, name, value)

    monkeypatch.setattr(retention, '_atomic', interrupt)
    with pytest.raises(KeyboardInterrupt):
        apply(root, result)
    assert not raw.exists()
    monkeypatch.setattr(retention, '_atomic', original)
    assert apply(root, result)['state'] == 'COMPLETE'


def test_partial_unlink_failure_reports_actual_progress_and_resumes(identity_root, monkeypatch):
    root = identity_root
    log(root)
    log(root, invocation='b' * 32)
    package(root, monkeypatch)
    result = plan(root)
    original = Path.unlink
    later = root / result['candidates'][1]['path']

    def fail(path, *args, **kwargs):
        if path == later:
            raise OSError('simulated unlink failure')
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'unlink', fail)
    failed = apply(root, result)
    assert failed['state'] == 'WAITING' and failed['changed'] is True
    assert failed['deleted_count'] == 1 and failed['resume_same_plan'] is True
    monkeypatch.setattr(Path, 'unlink', original)
    assert apply(root, result)['state'] == 'COMPLETE'


def test_changed_protection_after_interruption_blocks_resume(identity_root, monkeypatch):
    root = identity_root
    raw = log(root)
    package(root, monkeypatch)
    result = plan(root)
    original = Path.unlink

    def interrupt(path, *args, **kwargs):
        if path == raw:
            raise KeyboardInterrupt()
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'unlink', interrupt)
    with pytest.raises(KeyboardInterrupt):
        apply(root, result)
    monkeypatch.setattr(Path, 'unlink', original)
    ref = {'path': str(raw.relative_to(root)), 'sha256': hashlib.sha256(raw.read_bytes()).hexdigest()}
    assert apply(root, result, protected_references=[ref])['state'] == 'REJECTED'
    assert raw.exists()


def test_daily_hook_is_bounded_to_one_successful_check(identity_root, monkeypatch):
    root = identity_root
    log(root)
    package(root, monkeypatch)
    assert retention.maintenance_due(root, now=NOW, reference_inventory_complete=True)['state'] == 'COMPLETE'
    monkeypatch.setattr(retention, 'plan_retention', lambda *a, **k: pytest.fail('repeated scan'))
    assert retention.maintenance_due(root, now=NOW, reference_inventory_complete=True)['state'] == 'SKIPPED'


def test_history_reports_archive_catalog_after_raw_removal(identity_root, monkeypatch):
    root = identity_root
    log(root)
    package(root, monkeypatch)
    assert apply(root, plan(root))['state'] == 'COMPLETE'
    before = snapshot(root)
    result = history.query_history(root, date=DAY, invocation_id=INVOCATION)
    assert result['records'] == []
    assert result['archives']['state'] == 'ARCHIVED_AVAILABLE'
    assert result['archives']['verification'] == 'NOT_RUN'
    assert snapshot(root) == before


def test_symlink_or_invalid_configuration_fails_closed(identity_root, tmp_path):
    root = identity_root
    directory = root / 'logs/runtime'
    directory.mkdir(parents=True)
    (directory / DAY).symlink_to(tmp_path, target_is_directory=True)
    assert plan(root)['state'] == 'WAITING'
    config = root / 'configs/runtime_retention.toml'
    config.write_text('raw_days = 180\narchive_days = 30\n')
    assert plan(root)['state'] == 'WAITING'


def test_stdio_rotation_preserves_bytes_and_retention_guards(identity_root):
    root = identity_root
    config = root / 'configs/runtime_retention.toml'
    config.write_text('stdout_max_bytes=1024\n')
    raw = root / 'logs/scheduler-launchd.stdout.log'
    raw.parent.mkdir(parents=True, exist_ok=True)
    contents = b'normal output\n' * 100
    raw.write_bytes(contents)
    assert retention.rotate_stdio(root)['state'] == 'WAITING'
    result = retention.rotate_stdio(root, stopped_tasks=['workflow'], now=NOW - timedelta(days=31))
    assert result['state'] == 'COMPLETE' and raw.read_bytes() == b''
    packed = root / result['rotated'][0]['archive']
    assert gzip.decompress(packed.read_bytes()) == contents
    assert apply(root, plan(root))['state'] == 'COMPLETE'
    assert packed.exists() and not packed.with_suffix('').exists()


def test_stdout_rotation_refuses_live_process_even_with_stopped_declaration(identity_root, monkeypatch):
    root = identity_root
    log(root, closed=False)
    (root / 'configs/runtime_retention.toml').write_text('stdout_max_bytes=1024\n')
    path = root / 'logs/dashboard-refresh.stdout.log'
    path.write_bytes(b'output\n' * 200)
    monkeypatch.setattr(retention, 'probe_process', lambda pid: {'state': 'ALIVE', 'birth': 'BIRTH'})
    result = retention.rotate_stdio(root, stopped_tasks=['homepage'], now=NOW)
    assert result['state'] == 'WAITING' and path.stat().st_size > 0


def test_retention_lock_and_probe_error_preserve_all_sources(identity_root, monkeypatch):
    root = identity_root
    raw = log(root)
    package(root, monkeypatch)
    result = plan(root)
    with retention._lock(root):
        assert apply(root, result)['state'] == 'BUSY'
    assert raw.exists()
    log(root, invocation='c' * 32, closed=False)
    result = plan(root, process_probe=lambda pid: (_ for _ in ()).throw(RuntimeError()))
    assert result['state'] == 'WAITING' and raw.exists()


def test_stderr_and_referenced_stdout_are_not_silently_discarded(identity_root):
    root = identity_root
    (root / 'configs/runtime_retention.toml').write_text('stdout_max_bytes=1024\n')
    path = root / 'logs/scheduler-launchd.stderr.log'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'UNRESOLVED FAILURE\n' * 100)
    retention.rotate_stdio(root, stopped_tasks=['workflow'], now=NOW - timedelta(days=181))
    result = plan(root)
    assert not result['candidates']
    assert result['protected'][0]['reasons'] == ['UNASSESSED_STDERR']


def test_cli_plan_and_apply_are_explicit_and_business_free(identity_root, monkeypatch):
    root = identity_root
    log(root)
    package(root, monkeypatch)
    original_now = retention._now
    monkeypatch.setattr(retention, '_now', lambda value=None: NOW if value is None else original_now(value))
    parser = argparse.ArgumentParser()
    cli.register_commands(parser.add_subparsers(dest='command', required=True))
    missing, code = cli.execute(parser.parse_args(['runtime-retention-plan']), root)
    assert code == 2 and missing['reason'] == 'PROTECTION_INVENTORY_REQUIRED'
    proof = root / 'protection.json'
    proof.write_text(json.dumps({'reference_inventory_complete': True, 'protected_references': []}))
    args = ['--protection-manifest', str(proof)]
    result, code = cli.execute(parser.parse_args(['runtime-retention-plan', *args]), root)
    assert code == 0
    result, code = cli.execute(parser.parse_args(['runtime-retention-apply', *args,
                                                '--expected-plan', result['plan_id']]), root)
    assert code == 0 and result['state'] == 'COMPLETE'


def test_recent_append_does_not_invalidate_sealed_history(identity_root, monkeypatch):
    root = identity_root
    expired = log(root)
    package(root, monkeypatch)
    active = log(root, day=NOW.date().isoformat(), invocation='b' * 32, closed=False)
    initial = plan(root)
    assert {row['path'] for row in initial['candidates']} == {str(expired.relative_to(root))}
    assert str(active.relative_to(root)) not in {row['path'] for row in initial['evidence']}
    previous = active.read_bytes()
    active.write_bytes(previous + b'{"event":"EVENT"}\n')
    log(root, day=NOW.date().isoformat(), invocation='c' * 32)
    assert plan(root)['plan_id'] == initial['plan_id']
    assert apply(root, initial)['state'] == 'COMPLETE'
    assert active.read_bytes().startswith(previous)
    assert not expired.exists()


def test_changed_sealed_dependency_identified_before_unlink(identity_root, monkeypatch):
    root = identity_root
    raw = log(root)
    archive_path = root / package(root, monkeypatch)['archive_path']
    initial = plan(root)
    expected_size = archive_path.stat().st_size
    original = retention._atomic

    def append_after_plan(root, name, value):
        original(root, name, value)
        if '/pending/' in name:
            with archive_path.open('ab') as stream:
                stream.write(b'x')

    monkeypatch.setattr(retention, '_atomic', append_after_plan)
    result = apply(root, initial)
    assert result['reason'] == 'RETENTION_EVIDENCE_CHANGED'
    assert result['deleted_count'] == 0 and result['changed'] is False
    assert result['evidence_path'] == str(archive_path.relative_to(root))
    assert (result['expected_size'], result['observed_size']) == (expected_size, expected_size + 1)
    assert raw.is_file()


def test_retention_rejection_trace_only_discloses_runtime_evidence(identity_root):
    from china_stock_sim.runtime import recording, service_receipts

    path = 'logs/runtime/2026-02-01/' + 'a' * 32 + '.jsonl'
    fields = {'state': 'REJECTED', 'reason': 'RETENTION_EVIDENCE_CHANGED', 'evidence_path': path,
              'expected_size': 3150, 'observed_size': 3190, 'evidence_change': 'IDENTITY_CHANGED'}
    assert recording.safe_fields(fields) == fields
    assert 'evidence_path' not in recording.safe_fields({**fields, 'evidence_path': 'configs/private.toml'})
    service_receipts.maintenance(identity_root, 'retention', fields, NOW.isoformat())
    result = service_receipts.recent(identity_root, NOW)['retention']['last']
    assert result['evidence_path'] == path and result['observed_size'] == 3190


def _change_retained_file(path, change):
    import os

    if change == 'missing':
        path.unlink()
    elif change == 'same_size':
        stamp = path.stat()
        raw = path.read_bytes()
        path.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    elif change == 'replace':
        replacement = path.with_suffix('.replacement')
        replacement.write_bytes(path.read_bytes())
        replacement.replace(path)
    elif change == 'symlink':
        original = path.with_suffix('.held')
        path.rename(original)
        path.symlink_to(original)
    elif change == 'hardlink':
        path.with_suffix('.alias').hardlink_to(path)
    else:
        raise AssertionError(change)


@pytest.mark.parametrize('which', ['archive_path', 'manifest_path'])
@pytest.mark.parametrize('change', ['missing', 'same_size', 'replace', 'symlink', 'hardlink'])
def test_daily_retention_rechecks_surviving_pair_before_each_raw_unlink(identity_root, monkeypatch, which, change):
    from china_stock_sim.runtime import protection

    root = identity_root
    (root / 'docs').mkdir()
    first, second = [log(root, invocation=key * 32) for key in ('a', 'b')]
    pair = package(root, monkeypatch)
    original_atomic = retention._atomic
    target = root / pair[which]
    size = target.stat().st_size

    def change_after_first(root, name, value):
        original_atomic(root, name, value)
        if '/pending/' in name and len(value['deleted']) == 1:
            _change_retained_file(target, change)

    monkeypatch.setattr(retention, '_atomic', change_after_first)
    result = protection.maintain_runtime(root, now=NOW.isoformat())
    assert result['state'] == 'REJECTED' and result['reason'] == 'RETENTION_EVIDENCE_CHANGED'
    assert result['evidence_path'] == pair[which] and result['expected_size'] == size
    assert result['changed'] is True and result['deleted_count'] == 1
    assert not first.exists() and second.is_file()
    assert result['evidence_change'] == ('MISSING' if change == 'missing' else 'IDENTITY_CHANGED')


@pytest.mark.parametrize('which', ['compressed', 'manifest'])
@pytest.mark.parametrize('change', ['missing', 'same_size', 'replace', 'symlink', 'hardlink'])
def test_retention_rechecks_stdio_pair_at_final_guard(identity_root, which, change):
    root = identity_root
    (root / 'configs/runtime_retention.toml').write_text('stdout_max_bytes=1024\n')
    output = root / 'logs/scheduler-launchd.stdout.log'
    output.parent.mkdir(parents=True, exist_ok=True)
    contents = b'normal output\n' * 100
    output.write_bytes(contents)
    rotation = retention.rotate_stdio(root, stopped_tasks=['workflow'], now=NOW - timedelta(days=31))
    packed = root / rotation['rotated'][0]['archive']
    target = packed if which == 'compressed' else Path(str(packed) + '.json')
    size = target.stat().st_size

    def change_before_unlink():
        _change_retained_file(target, change)
        return True

    result = retention.maintenance_due(root, now=NOW, reference_inventory_complete=True,
                                       protection_guard=change_before_unlink)
    assert result['reason'] == 'RETENTION_EVIDENCE_CHANGED' and result['state'] == 'REJECTED'
    assert result['evidence_path'] == str(target.relative_to(root)) and result['expected_size'] == size
    assert result['deleted_count'] == 0 and result['changed'] is False
    assert packed.with_suffix('').read_bytes() == contents


def test_old_pending_rebinds_physical_identity_once_for_shared_archive(identity_root, monkeypatch):
    root = identity_root
    raws = [log(root, invocation=key * 32) for key in 'abcd']
    pair = package(root, monkeypatch)
    old = plan(root)
    assert old['schema_version'] == 1
    assert all(set(row) == {'path', 'sha256', 'size', 'inode', 'mtime_ns'} for row in old['evidence'])
    raws[0].unlink()
    retention._atomic(root, f"{retention.BASE}/pending/{old['plan_id']}.json",
                      {'plan': old, 'deleted': [str(raws[0].relative_to(root))], 'started_at': NOW.isoformat()})
    calls = []
    original = retention._file

    def counted(root, name, *args, **kwargs):
        calls.append(name)
        return original(root, name, *args, **kwargs)

    monkeypatch.setattr(retention, '_file', counted)
    result = apply(root, old)
    assert result['state'] == 'COMPLETE' and result['deleted_count'] == 4
    assert calls.count(pair['archive_path']) == calls.count(pair['manifest_path']) == 1
    assert not any(path.exists() for path in raws)
    assert archive.verify_archive(root, pair['archive_path'])['state'] == 'READY'


def test_homepage_success_needs_both_maintenance_receipts_and_intact_log():
    rows = [{'event': 'START', 'scheduled': True}]
    for stage, outcome in [('homepage.refresh', 'DASHBOARD_PUBLISHED'),
                           ('runtime.archive', 'COMPLETE'), ('runtime.maintenance', 'SKIPPED')]:
        rows += [{'event': 'STAGE_START', 'stage': stage, 'stage_id': stage},
                 {'event': 'STAGE_END', 'stage': stage, 'stage_id': stage, 'result': {'state': outcome}}]
        if stage.startswith('runtime.'):
            rows.append({'event': 'EVENT', 'kind': stage.split('.')[1], 'status': outcome})
    rows.append({'event': 'END', 'exit_code': 0, 'dropped_events': 0,
                 'result_state': 'DASHBOARD_PUBLISHED'})

    def status(items):
        raw = b''.join(identity.encode(dict(row, sequence=i, task=row.get('task', 'homepage'),
                       invocation_id=INVOCATION, recorded_at=NOW.isoformat()))
                       for i, row in enumerate(items, 1))
        return retention._log_status(raw, set(), None)[0]

    assert status(rows) is None
    for index, change in [(0, {'task': 'workflow'}), (2, {'exception': 'ERROR'}),
                          (4, {'result': {'state': 'PARTIAL'}}), (5, {'status': 'FAILED'}),
                          (7, {'stage_id': 'other'}), (8, {'status': 'WAITING'}),
                          (-1, {'exit_code': 2}), (-1, {'dropped_events': 1})]:
        altered = rows.copy()
        altered[index] = {**rows[index], **change}
        assert status(altered) == 'UNRESOLVED_FAILURE'
    assert status(rows[:8] + rows[9:]) == 'UNRESOLVED_FAILURE'
