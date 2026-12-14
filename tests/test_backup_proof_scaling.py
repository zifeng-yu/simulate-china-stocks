"""Large physical closures retain the same strict, disposable proof contract."""

import hashlib
import json
import os
import subprocess
import sys
from copy import deepcopy

import pytest

from china_stock_sim.ledger import backup_proofs as segments
from china_stock_sim.ledger import decision_evidence as cache
from china_stock_sim.ledger.backup_links import VerifiedLinkBatch, identity
from china_stock_sim.ledger.kernel import digest


def files_at(root, count, *, long=False, archive='manual-isolated'):
    folder = root / 'data/backups/ledger' / archive / 'evidence'
    if long:
        folder /= 'x' * 160
    folder.mkdir(parents=True)
    checksum = hashlib.sha256(b'evidence').hexdigest()
    result = []
    for number in range(count):
        path = folder / f'{number:05}.json'
        path.write_bytes(b'evidence')
        result.append({'path': str(path.relative_to(root)), 'sha256': checksum,
                       'file_identity': identity(path)['stamp']})
    return result


@pytest.fixture(scope='module')
def large_closure(tmp_path_factory):
    root = tmp_path_factory.mktemp('large-backup-proof')
    return root, files_at(root, 6500, long=True)


def remember(root, files, key=None):
    key = key or digest({'members': len(files)})
    with cache.verification_scope(root, persist=True) as metrics:
        cache.remember_validation(root, segments.KIND, key, files)
    return key, cache._validation_key(root, segments.KIND, key), dict(metrics)


def disk_snapshot(root):
    base = root / 'data/state/verification'
    return {str(p.relative_to(root)): p.read_bytes() for p in base.rglob('*') if p.is_file()}


def link_files(root, files):
    batch = VerifiedLinkBatch(root)
    target = root / 'data/backups/ledger/manual-next/evidence'
    target.mkdir(parents=True)
    for number, item in enumerate(files):
        source = root / item['path']
        before = identity(source)
        os.link(source, target / f'{number}.json')
        after = identity(source)
        batch.linked(source, before, after, item['sha256'])
    return batch


@pytest.mark.parametrize('count', [4094, 4096, 4097, 4132, 4653, 6500])
def test_large_proof_has_bounded_segments_and_only_small_memory_root(large_closure, count):
    root, all_files = large_closure
    key, proof_id, metrics = remember(root, all_files[:count])
    proof = cache._VALIDATIONS[proof_id]
    assert proof['format'] == segments.FORMAT
    assert proof['dependency_count'] == count and 'dependencies' not in proof
    assert len(json.dumps(proof).encode()) < segments.MAX_ROOT_BYTES
    assert sum(row['count'] for row in proof['segments']) == count
    assert all(row['count'] <= segments.MAX_SEGMENT_ITEMS and row['bytes'] <= segments.MAX_SEGMENT_BYTES
               for row in proof['segments'])
    assert metrics['backup_proof_segments_written'] == len(proof['segments'])
    cache._VALIDATIONS.clear()
    with cache.verification_scope(root, persist=False) as read_metrics:
        assert cache.cached_validation(root, segments.KIND, key)
    assert read_metrics['backup_proof_dependencies_checked'] == count
    assert read_metrics['backup_proof_hits'] == 1


def test_over_two_megabyte_closure_is_hot_in_new_readonly_process(large_closure):
    root, files = large_closure
    assert len(json.dumps(files).encode()) > 2_000_000
    key, _, _ = remember(root, files)
    before = disk_snapshot(root)
    child = '''
import sys
from pathlib import Path
from china_stock_sim.ledger import decision_evidence as cache
root=Path(sys.argv[1])
with cache.verification_scope(root,persist=False) as metrics:
    assert cache.cached_validation(root,'backup_archive_layout_v2',sys.argv[2])
    assert metrics['backup_proof_dependencies_checked']==6500
'''
    result = subprocess.run([sys.executable, '-c', child, str(root), key],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr + result.stdout
    assert disk_snapshot(root) == before


def test_readonly_remember_never_creates_large_memory_or_disk_cache(tmp_path):
    files = files_at(tmp_path, 4097)
    key = digest('readonly')
    with cache.verification_scope(tmp_path, persist=False):
        cache.remember_validation(tmp_path, segments.KIND, key, files)
    assert not (tmp_path / 'data/state/verification').exists()
    assert cache._validation_key(tmp_path, segments.KIND, key) not in cache._VALIDATIONS


def test_small_readonly_proof_keeps_bounded_legacy_memory_cache_and_clear_semantics(tmp_path):
    files = files_at(tmp_path, 3)
    key = digest('small-readonly')
    with cache.verification_scope(tmp_path, persist=False):
        cache.remember_validation(tmp_path, segments.KIND, key, files)
        assert cache.cached_validation(tmp_path, segments.KIND, key)
        assert not cache.cached_validation(tmp_path, segments.KIND, key, persistent_only=True)
    assert not (tmp_path / 'data/state/verification').exists()
    cache._VALIDATIONS.clear()
    assert not cache.cached_validation(tmp_path, segments.KIND, key)


def test_readonly_backup_memory_has_shared_byte_and_entry_bounds(tmp_path, monkeypatch):
    files = files_at(tmp_path, 3)
    cache._VALIDATIONS.clear()
    keys = [digest({'readonly': n}) for n in range(9)]
    for key in keys:
        with cache.verification_scope(tmp_path, persist=False):
            cache.remember_validation(tmp_path, segments.KIND, key, files)
    assert len(cache._BACKUP_MEMORY) == 8
    assert sum(cache._BACKUP_MEMORY.values()) <= cache._MAX_BACKUP_MEMORY_BYTES
    assert not cache.cached_validation(tmp_path, segments.KIND, keys[0])
    assert cache.cached_validation(tmp_path, segments.KIND, keys[-1])
    monkeypatch.setattr(cache, '_MAX_BACKUP_MEMORY_BYTES', 1)
    with cache.verification_scope(tmp_path, persist=False):
        cache.remember_validation(tmp_path, segments.KIND, digest('byte-bound'), files)
    assert not cache._BACKUP_MEMORY


def test_memory_backup_is_isolated_by_root_and_rechecks_every_guard(tmp_path):
    first, second = tmp_path / 'first', tmp_path / 'second'
    files = files_at(first, 3)
    second_files = files_at(second, 3)
    key = digest('same logical key')
    with cache.verification_scope(first, persist=False):
        cache.remember_validation(first, segments.KIND, key, files)
    assert cache.cached_validation(first, segments.KIND, key)
    assert not cache.cached_validation(second, segments.KIND, key)
    (first / files[0]['path']).chmod(0o400)
    assert not cache.cached_validation(first, segments.KIND, key)
    assert (second / second_files[0]['path']).read_bytes() == b'evidence'


def test_current_legacy_small_flat_proof_remains_compatible(tmp_path):
    files = files_at(tmp_path, 3)
    key = digest('legacy-small')
    proof_id = cache._validation_key(tmp_path, segments.KIND, key)
    with cache.verification_scope(tmp_path, persist=True):
        assert cache._save_receipt(tmp_path, proof_id, kind=segments.KIND,
            content_hash=key, dependencies=files, details=None)
    cache._VALIDATIONS.clear()
    assert cache.cached_validation(tmp_path, segments.KIND, key)


@pytest.mark.parametrize('damage', ['missing', 'bytes', 'symlink', 'duplicate', 'wrong_index', 'unknown_format'])
def test_bad_or_incomplete_segment_never_confers_hot_trust(tmp_path, damage):
    files = files_at(tmp_path, 257)
    key, proof_id, _ = remember(tmp_path, files)
    proof = deepcopy(cache._VALIDATIONS[proof_id])
    path = segments._segment_path(tmp_path, proof_id, 1)
    if damage == 'missing':
        path.unlink()
    elif damage == 'bytes':
        path.write_bytes(path.read_bytes() + b' ')
    elif damage == 'symlink':
        other = tmp_path / 'copied-segment'
        other.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(other)
    else:
        body = json.loads(path.read_bytes())
        if damage == 'duplicate':
            body['dependencies'][0] = segments._item(files[0])
        elif damage == 'wrong_index':
            body['index'] = 0
        else:
            body['format'] = 'unknown'
        raw = segments._encoded(body)
        path.write_bytes(raw)
        proof['segments'][1]['bytes'] = len(raw)
        proof['segments'][1]['sha256'] = hashlib.sha256(raw).hexdigest()
        with cache.verification_scope(tmp_path, persist=True):
            cache._save_receipt(tmp_path, proof_id, **{k: v for k, v in proof.items()
                               if k not in {'identity', 'state', 'validator'}})
    cache._VALIDATIONS.clear()
    assert not cache.cached_validation(tmp_path, segments.KIND, key)


@pytest.mark.parametrize('damage', ['missing', 'size_mtime', 'chmod', 'symlink'])
def test_dependency_identity_change_invalidates_segmented_proof(tmp_path, damage):
    files = files_at(tmp_path, 257)
    key, _, _ = remember(tmp_path, files)
    path = tmp_path / files[-1]['path']
    before = path.stat()
    if damage == 'missing':
        path.unlink()
    elif damage == 'size_mtime':
        path.write_bytes(b'EVIDENCE')
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    elif damage == 'chmod':
        path.chmod(0o400)
    else:
        other = tmp_path / 'same-content'
        other.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(other)
    assert not cache.cached_validation(tmp_path, segments.KIND, key)


def test_new_validator_never_rebinds_or_reuses_old_proof(tmp_path, monkeypatch):
    files = files_at(tmp_path, 257)
    key, _, _ = remember(tmp_path, files)
    batch = link_files(tmp_path, files)
    before = disk_snapshot(tmp_path)
    monkeypatch.setattr(cache, 'verification_identity', lambda: 'f' * 64)
    with cache.verification_scope(tmp_path, persist=True):
        result = cache.rebind_verified_dependencies(tmp_path, batch.transitions())
    assert result['rebound'] == 0
    assert not cache.cached_validation(tmp_path, segments.KIND, key)
    assert disk_snapshot(tmp_path) == before


def test_large_rebind_is_prioritized_and_does_not_accumulate_segments(tmp_path):
    files = files_at(tmp_path, 4653)
    key, proof_id, _ = remember(tmp_path, files)
    prior_names = set(disk_snapshot(tmp_path))
    directory = tmp_path / 'data/state/verification'
    for number in range(12):
        (directory / f'unrelated-{number}.json').write_text('{}')
    batch = link_files(tmp_path, files)
    assert not cache.cached_validation(tmp_path, segments.KIND, key)
    cache._VALIDATIONS.clear()
    with cache.verification_scope(tmp_path, persist=True):
        result = cache.rebind_verified_dependencies(tmp_path, batch.transitions(), max_receipts=1)
    assert result['rebound'] == result['priority_rebound'] == 1
    assert result['truncated'] and result['write_failures'] == 0
    assert cache.cached_validation(tmp_path, segments.KIND, key)
    assert set(disk_snapshot(tmp_path)) == prior_names | {
        str((directory / f'unrelated-{n}.json').relative_to(tmp_path)) for n in range(12)}
    assert 'dependencies' not in cache._VALIDATIONS[proof_id]


def test_hot_execution_proof_precedes_multiple_backups_under_shared_byte_budget(tmp_path):
    files = files_at(tmp_path, 257)
    for number in range(3):
        remember(tmp_path, files, digest({'backup': number}))
    key = digest('hot execution summary')
    proof_id = cache._validation_key(tmp_path, 'public_plan_summary', key)
    with cache.verification_scope(tmp_path, persist=True):
        cache.remember_validation(tmp_path, 'public_plan_summary', key, files[:1])
    byte_budget = cache._receipt_path(tmp_path, proof_id).stat().st_size
    with cache.verification_scope(tmp_path, persist=True):
        assert cache.cached_validation(tmp_path, 'public_plan_summary', key)
        batch = link_files(tmp_path, files)
        result = cache.rebind_verified_dependencies(tmp_path, batch.transitions(), max_bytes=byte_budget)
    assert result['truncated'] and result['read_bytes'] == byte_budget
    assert result['priority_rebound'] == result['rebound'] == 1
    cache._VALIDATIONS.clear()
    assert cache.cached_validation(tmp_path, 'public_plan_summary', key)
    assert not cache.cached_validation(tmp_path, segments.KIND, digest({'backup': 0}))


def test_unapproved_ctime_does_not_rebind(tmp_path):
    files = files_at(tmp_path, 257)
    key, _, _ = remember(tmp_path, files)
    batch = link_files(tmp_path, files[:-1])
    os.link(tmp_path / files[-1]['path'], tmp_path / 'unapproved')
    with cache.verification_scope(tmp_path, persist=True):
        result = cache.rebind_verified_dependencies(tmp_path, batch.transitions())
    assert result['rebound'] == 0
    assert not cache.cached_validation(tmp_path, segments.KIND, key)


def test_segment_read_budget_is_shared_and_truncation_never_publishes_root(tmp_path):
    files = files_at(tmp_path, 257)
    key, proof_id, _ = remember(tmp_path, files)
    batch = link_files(tmp_path, files)
    root_path = cache._receipt_path(tmp_path, proof_id)
    before = root_path.read_bytes()
    proof = json.loads(before)['verification']
    maximum = len(before) + proof['segments'][0]['bytes']
    with cache.verification_scope(tmp_path, persist=True):
        result = cache.rebind_verified_dependencies(tmp_path, batch.transitions(), max_bytes=maximum)
    assert result['truncated'] and result['read_bytes'] <= maximum
    assert root_path.read_bytes() == before
    assert not cache.cached_validation(tmp_path, segments.KIND, key)


@pytest.mark.parametrize('failure', ['segment', 'root'])
def test_partial_cache_publication_is_observable_and_not_hot(tmp_path, monkeypatch, failure):
    files = files_at(tmp_path, 257)
    if failure == 'root':
        monkeypatch.setattr(cache, '_save_receipt', lambda *a, **k: False)
    else:
        original = segments._write
        def interrupted(path, raw):
            if path.name == '1.json':
                raise OSError('isolated cache failure')
            return original(path, raw)
        monkeypatch.setattr(segments, '_write', interrupted)
    key, _, metrics = remember(tmp_path, files)
    assert metrics['backup_proof_write_failures'] == 1
    assert not cache.cached_validation(tmp_path, segments.KIND, key)


def test_scale_limit_is_a_diagnosed_cache_miss(tmp_path, monkeypatch):
    files = files_at(tmp_path, 3)
    monkeypatch.setattr(segments, 'MAX_DEPENDENCIES', 2)
    key, _, metrics = remember(tmp_path, files)
    assert metrics['backup_proof_scale_rejections'] == 1
    assert not cache.cached_validation(tmp_path, segments.KIND, key)


def test_guard_changed_after_full_check_is_not_saved_as_current(tmp_path):
    files = files_at(tmp_path, 3)
    path = tmp_path / files[0]['path']
    path.write_bytes(b'replaced')
    with pytest.raises(ValueError, match='核验后发生变化'):
        remember(tmp_path, files)


def test_proof_helpers_are_bound_to_validator_identity():
    cache.verification_identity()
    names = {name for name, _ in cache._RULE_CACHE[0]}
    assert {'ledger/backup_proofs.py', 'ledger/backup_verification.py'} <= names


@pytest.mark.parametrize('damage', ['missing', 'bytes', 'symlink', 'count', 'unknown_format', 'empty'])
def test_published_root_is_required_even_when_memory_is_warm(tmp_path, damage):
    files = files_at(tmp_path, 3)
    key, proof_id, _ = remember(tmp_path, files)
    path = cache._receipt_path(tmp_path, proof_id)
    if damage == 'missing':
        path.unlink()
    elif damage == 'bytes':
        path.write_bytes(b'broken')
    elif damage == 'symlink':
        other = tmp_path / 'old-root'
        other.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(other)
    else:
        value = json.loads(path.read_bytes())['verification']
        if damage == 'empty':
            value.update(dependency_count=0, segments=[])
        else:
            value['dependency_count' if damage == 'count' else 'format'] = 4 if damage == 'count' else 'unknown'
        path.write_text(json.dumps({'verification': value, 'sha256': digest(value)}))
    assert not cache.cached_validation(tmp_path, segments.KIND, key)


def test_rebind_segment_write_failure_is_partial_and_cold(tmp_path, monkeypatch):
    files = files_at(tmp_path, 257)
    key, _, _ = remember(tmp_path, files)
    batch = link_files(tmp_path, files)
    monkeypatch.setattr(segments, '_write', lambda *a: (_ for _ in ()).throw(OSError('cache disk full')))
    with cache.verification_scope(tmp_path, persist=True):
        result = cache.rebind_verified_dependencies(tmp_path, batch.transitions())
    assert result['state'] == 'PARTIAL' and result['write_failures'] == 1
    assert not cache.cached_validation(tmp_path, segments.KIND, key)


def test_foreign_archive_members_are_not_published(tmp_path):
    files = files_at(tmp_path, 2) + files_at(tmp_path, 1, archive='manual-other')
    key, _, metrics = remember(tmp_path, files)
    assert metrics['backup_proof_write_failures'] == 1
    assert not cache.cached_validation(tmp_path, segments.KIND, key)


def old_generation(tmp_path, monkeypatch):
    files = files_at(tmp_path, 3)
    monkeypatch.setattr(cache, 'verification_identity', lambda: 'a' * 64)
    key, proof_id, _ = remember(tmp_path, files)
    monkeypatch.setattr(cache, 'verification_identity', lambda: 'b' * 64)
    return files, key, proof_id


def test_cleanup_replaces_only_same_archive_same_manifest_old_validator(tmp_path, monkeypatch):
    files, key, old_id = old_generation(tmp_path, monkeypatch)
    _, new_id, metrics = remember(tmp_path, files, key)
    assert metrics['backup_proof_cleanup_replaced_validators'] == 1
    assert metrics['backup_proof_cleanup_files'] == 2
    assert not cache._receipt_path(tmp_path, old_id).exists()
    assert not segments._directory(tmp_path, old_id).exists()
    assert cache._receipt_path(tmp_path, new_id).exists()
    assert cache.cached_validation(tmp_path, segments.KIND, key)
    before = set(disk_snapshot(tmp_path))
    remember(tmp_path, files, key)
    assert set(disk_snapshot(tmp_path)) == before


def test_cleanup_retired_archive_keeps_business_files_and_other_proofs(tmp_path):
    files = files_at(tmp_path, 3)
    _, old_id, _ = remember(tmp_path, files)
    archived = tmp_path / 'data/backups/ledger/manual-isolated'
    preserved = tmp_path / 'removed-archive-fixture'
    archived.rename(preserved)
    next_files = files_at(tmp_path, 2, archive='manual-next')
    _, _, metrics = remember(tmp_path, next_files, digest('next archive'))
    assert metrics['backup_proof_cleanup_retired_archives'] == 1
    assert not segments._directory(tmp_path, old_id).exists()
    assert all((preserved / 'evidence' / f'{n:05}.json').read_bytes() == b'evidence' for n in range(3))


@pytest.mark.parametrize('hold', ['unknown', 'symlink', 'schema', 'budget', 'shared_inode', 'cross_archive', 'new_root_failure'])
def test_cleanup_preflights_entire_candidate_and_holds_unknown_or_unproven(tmp_path, monkeypatch, hold):
    files, key, old_id = old_generation(tmp_path, monkeypatch)
    old_root = cache._receipt_path(tmp_path, old_id)
    old_folder = segments._directory(tmp_path, old_id)
    if hold == 'unknown':
        (old_folder / 'unknown.tmp').write_text('keep')
    elif hold == 'symlink':
        target = old_folder / '0.json'
        other = tmp_path / 'segment-copy'
        other.write_bytes(target.read_bytes())
        target.unlink()
        target.symlink_to(other)
    elif hold == 'schema':
        value = json.loads(old_root.read_bytes())['verification']
        value['format'] = 'unknown'
        old_root.write_text(json.dumps({'verification': value, 'sha256': digest(value)}))
    elif hold == 'budget':
        monkeypatch.setattr(segments, 'MAX_CLEANUP_BYTES', old_root.stat().st_size)
    elif hold == 'shared_inode':
        os.link(old_folder / '0.json', tmp_path / 'shared-segment')
    elif hold == 'cross_archive':
        files = files_at(tmp_path, 3, archive='manual-other')
        # Even an identical claimed manifest key must never retire another archive.
    else:
        monkeypatch.setattr(cache, '_save_receipt', lambda *a, **k: False)
    before = {p: p.read_bytes() for p in [old_root, old_folder / '0.json']}
    remember(tmp_path, files, key)
    assert all(path.read_bytes() == raw for path, raw in before.items())
    assert old_folder.exists()


def test_cleanup_rechecks_archive_absence_immediately_before_deletion(tmp_path, monkeypatch):
    files = files_at(tmp_path, 3)
    _, old_id, _ = remember(tmp_path, files)
    archived = tmp_path / 'data/backups/ledger/manual-isolated'
    archived.rename(tmp_path / 'removed-archive-fixture')
    real_absent = segments._absent
    calls = 0
    def reappeared(path):
        nonlocal calls
        if path == archived:
            calls += 1
            if calls == 2:
                archived.mkdir()
        return real_absent(path)
    monkeypatch.setattr(segments, '_absent', reappeared)
    next_files = files_at(tmp_path, 2, archive='manual-next')
    remember(tmp_path, next_files, digest('new archive'))
    assert calls == 2
    assert cache._receipt_path(tmp_path, old_id).exists()
    assert (segments._directory(tmp_path, old_id) / '0.json').exists()


@pytest.mark.parametrize('mutation', ['link', 'unlink', 'same_size_rewrite', 'replace', 'chmod', 'symlink'])
def test_sealed_writer_refreshes_only_identical_physical_evidence(tmp_path, mutation):
    files = files_at(tmp_path, 3)
    path = tmp_path / files[1]['path']
    alias = tmp_path / 'alias'
    if mutation == 'unlink':
        os.link(path, alias)
        files[1]['file_identity'] = identity(path)['stamp']
    key, _, _ = remember(tmp_path, files)
    old_stat = path.stat()
    if mutation == 'link':
        os.link(path, alias)
    elif mutation == 'unlink':
        alias.unlink()
    elif mutation == 'same_size_rewrite':
        path.write_bytes(b'EVIDENCE')
        os.utime(path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    elif mutation == 'replace':
        alias.write_bytes(path.read_bytes())
        alias.replace(path)
    elif mutation == 'chmod':
        path.chmod(0o400)
    else:
        path.rename(alias)
        path.symlink_to(alias)
    with cache.verification_scope(tmp_path, persist=True) as metrics:
        ready, _ = cache.check_sealed_proof(tmp_path, key, 'manual-isolated', expired=lambda: False)
        assert ready is (mutation in ('link', 'unlink'))
        assert cache.cached_validation(tmp_path, segments.KIND, key) is ready
        if ready:
            assert metrics['backup_recheck_bytes'] == old_stat.st_size


def test_paused_physical_recheck_persists_and_checks_all_members_at_finish(tmp_path):
    files = files_at(tmp_path, 300)
    key, _, _ = remember(tmp_path, files)
    for i in (7, 260, 299):
        os.link(tmp_path/files[i]['path'], tmp_path/f'alias-{i}')
    observed = []
    with cache.verification_scope(tmp_path, persist=True) as metrics:
        for _ in range(5):
            cache._VALIDATIONS.clear()
            checked, _ = cache.check_sealed_proof(tmp_path, key, 'manual-isolated', expired=lambda: True)
            if checked is True:
                break
            observed.append(checked['units_completed'])
        assert checked is True and observed == sorted(set(observed))
        assert metrics['backup_recheck_bytes'] == 3 * len(b'evidence')
        assert cache.cached_validation(tmp_path, segments.KIND, key)
        os.link(tmp_path/files[10]['path'], tmp_path/'next')
        os.link(tmp_path/files[280]['path'], tmp_path/'last')
        assert isinstance(cache.check_sealed_proof(tmp_path, key, 'manual-isolated', expired=lambda: True)[0], dict)
        (tmp_path/files[0]['path']).write_bytes(b'TAMPERED')
        assert cache.check_sealed_proof(tmp_path, key, 'manual-isolated', expired=lambda: False)[0] is False


def test_failed_sealed_root_publish_never_returns_ready(tmp_path, monkeypatch):
    files = files_at(tmp_path, 3)
    key, _, _ = remember(tmp_path, files)
    os.link(tmp_path/files[0]['path'], tmp_path/'alias')
    with cache.verification_scope(tmp_path, persist=True):
        monkeypatch.setattr(cache, '_save_receipt', lambda *a, **kw: False)
        assert cache.check_sealed_proof(tmp_path, key, 'manual-isolated', expired=lambda: False)[0] is False
        assert not cache.cached_validation(tmp_path, segments.KIND, key)


def test_large_copy_receipt_requires_exact_archive_alias_and_sha(tmp_path):
    from china_stock_sim.ledger import maintenance
    rel = 'data/plans/object'
    source = tmp_path/rel
    source.parent.mkdir(parents=True)
    source.write_bytes(b'x' * 1024 * 1024)
    checksum = hashlib.sha256(source.read_bytes()).hexdigest()
    item = {'path': rel, 'sha256': checksum}
    folder = tmp_path/'data/backups/ledger/manual-isolated/evidence'
    with cache.verification_scope(tmp_path, persist=True) as metrics:
        maintenance._copy_evidence(tmp_path, folder, item)
        path = folder/rel
        key, _, _ = remember(tmp_path, [{'path':str(path.relative_to(tmp_path)), 'sha256':checksum,
                                         'file_identity':identity(path)['stamp']}])
        maintenance._copy_evidence(tmp_path, tmp_path/'data/backups/ledger/other/evidence', item)
        assert cache.check_sealed_proof(tmp_path, key, 'manual-isolated', expired=lambda: False)[0] is True
        assert metrics['backup_recheck_copy_receipts'] == 1
        assert not metrics.get('backup_recheck_bytes')
        stamp = source.stat()
        source.write_bytes(b'y' * stamp.st_size)
        os.utime(source, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        assert cache.check_sealed_proof(tmp_path, key, 'manual-isolated', expired=lambda: False)[0] is False


def test_read_only_request_never_repairs_existing_sealed_proof(tmp_path):
    files = files_at(tmp_path, 2)
    key, _, _ = remember(tmp_path, files)
    os.link(tmp_path/files[0]['path'], tmp_path/'alias')
    before = disk_snapshot(tmp_path)
    with cache.verification_scope(tmp_path, persist=False):
        assert cache.check_sealed_proof(tmp_path, key, 'manual-isolated', expired=lambda: False)[0] is False
    assert disk_snapshot(tmp_path) == before
