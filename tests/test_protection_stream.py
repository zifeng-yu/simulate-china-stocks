"""Physical protection recovery across successive small byte grants."""
import hashlib
import json
import os
import subprocess
import sys

import pytest
from test_runtime_identity import identity_root
from test_runtime_protection import LOG_A, LOG_B, evidence, put

from china_stock_sim.common import audit_archive
from china_stock_sim.runtime import protection, protection_stream

assert identity_root


def scan(root, budget):
    result = protection.protection_inventory(root, max_scan_bytes=budget)
    assert result['bytes_scanned'] <= budget, result
    if result['state'] == 'WAITING':
        assert not result['reference_inventory_complete']
        assert 'manifest_hash' not in json.loads((root / protection.CACHE).read_bytes())['body']
    return result


def finish(root, budget, limit=300):
    for i in range(limit):
        result = scan(root, budget)
        if result['state'] == 'READY':
            return result, i + 1
    pytest.fail(str(result))


def cached(root):
    return json.loads((root / protection.CACHE).read_bytes())['body']


@pytest.mark.parametrize('accelerated', [False, True])
def test_stream_sha_is_standard_across_block_edges(advanced_sample, monkeypatch, accelerated):
    if not accelerated:
        monkeypatch.setattr(protection_stream, '_native_blocks', lambda: None)
    for size in (0, 1, 55, 56, 63, 64, 65, 119, 120, 8199):
        data = advanced_sample[:size]
        hashed = protection_stream.Digest()
        for i in range(0, size, 31):
            hashed.update(data[i:i + 31])
            hashed = protection_stream.Digest(json.loads(json.dumps(hashed.export())))
        assert hashed.hexdigest() == hashlib.sha256(data).hexdigest()


@pytest.fixture
def advanced_sample():
    return bytes(range(251)) * 40


def test_doc_reference_and_target_restart_across_process_then_revalidate_only_changed_target(tmp_path):
    doc = 'docs/reference.txt'
    # A slash escape, the path, and final HEX digits cross independent page boundaries.
    text = (b'.' * 15 + LOG_A.encode().replace(b'/', b'\\u002f') + b' ' + LOG_B.encode()
            + b' ' + b'x' * 150)
    put(tmp_path, doc, text)
    target = put(tmp_path, LOG_A, b'first' * 65)
    put(tmp_path, LOG_B, b'B')
    budget = 19
    for _ in range(70):
        current = scan(tmp_path, budget)
        if cached(tmp_path).get('target_cursors', {}).get(LOG_A):
            break
    assert current['reason'] == 'PROTECTION_TARGET_SCAN_PENDING'
    assert cached(tmp_path)['sources'][doc]['sha256'] == hashlib.sha256(text).hexdigest()
    prior = cached(tmp_path)['sources'][doc]
    target.write_bytes(b'changed' * 51)
    # Real interpreter restart of the scanner. Only the changed target restarts.
    result = subprocess.run([sys.executable, '-B', '-c',
        'import sys;from china_stock_sim.runtime.protection import protection_inventory;'
        'print(protection_inventory(sys.argv[1],max_scan_bytes=19)["state"])', str(tmp_path)],
        capture_output=True, check=True)
    assert result.stdout.strip() == b'WAITING'
    assert cached(tmp_path)['target_cursors'][LOG_A]['position']['offset'] == budget
    final, count = finish(tmp_path, budget)
    assert count > 3
    assert cached(tmp_path)['sources'][doc] == prior
    assert {r['path']: r['sha256'] for r in final['protected_references']} == {
        LOG_A: hashlib.sha256(target.read_bytes()).hexdigest(), LOG_B: hashlib.sha256(b'B').hexdigest()}


@pytest.mark.parametrize('compressed', [False, True])
def test_sealed_evidence_resumes_and_authenticates_both_representations(tmp_path, compressed):
    raw = (b'header ' + LOG_A.encode() + os.urandom(29)) * 45
    name = evidence(tmp_path, raw)
    put(tmp_path, LOG_A, 'a')
    if compressed:
        assert audit_archive.archive_file(tmp_path, name, apply=True)['changed']
    final, count = finish(tmp_path, 79)
    assert count > 4 and final['protected_references'][0]['path'] == LOG_A
    assert cached(tmp_path)['sources'][name]['sha256'] == hashlib.sha256(raw).hexdigest()
    if compressed:
        envelope = tmp_path / name
        body = json.loads(envelope.read_bytes()[len(audit_archive.MAGIC):])
        body['object_ref']['_evidence_ref']['stored_sha256'] = '0' * 64
        envelope.chmod(0o600)
        envelope.write_bytes(audit_archive.MAGIC + json.dumps(body).encode())
    else:
        (tmp_path / name).write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    for _ in range(200):
        bad = scan(tmp_path, 97)
        if bad.get('reason') == 'PROTECTION_ORIGINAL_HASH_MISMATCH':
            break
    assert bad['reason'] == 'PROTECTION_ORIGINAL_HASH_MISMATCH'
    assert cached(tmp_path)['failed_sources'][name]['reason'] == bad['reason']


def test_oversize_raw_matching_wrapper_magic_is_verified_without_layout_full_read(tmp_path, monkeypatch):
    raw = audit_archive.MAGIC + b'X' * 25000 + LOG_B.encode()
    name = evidence(tmp_path, raw)
    put(tmp_path, LOG_B, 'b')
    monkeypatch.setattr(audit_archive, 'layout', lambda *a: pytest.fail('large raw read before grant'))
    final, count = finish(tmp_path, 401)
    assert count > 40 and final['protected_references'][0]['path'] == LOG_B
    assert cached(tmp_path)['sources'][name]['sha256'] == hashlib.sha256(raw).hexdigest()


def test_new_reference_after_planning_stops_actual_unlink(identity_root, monkeypatch):
    from test_runtime_retention import NOW, log, package

    from china_stock_sim.runtime import retention

    raw = log(identity_root)
    package(identity_root, monkeypatch)
    original = retention._apply_locked

    def write_new_reference(root, name, args, **kwargs):
        put(root, 'docs/late-reference.txt', str(raw.relative_to(root)))
        return original(root, name, args, **kwargs)

    monkeypatch.setattr(retention, '_apply_locked', write_new_reference)
    result = protection.maintain_runtime(identity_root, now=NOW)
    assert result['reason'] == 'PROTECTION_INVENTORY_CHANGED' and result['deleted_count'] == 0
    assert raw.is_file()
