"""Backup-time optimization mechanisms: partitioned cache, link-journal chains,
witnessed rebind, export source memo and scope-level raw cache.

Every reuse path must keep the original strict identity/sha checks; any doubt
falls back to the cold full-verification path.
"""

import hashlib
import json
import os
import stat
from copy import deepcopy
from pathlib import Path

import pytest
from test_backup_cache_rebinding import clear_memory, linked, rebind, seed
from test_ledger_backup_objects import add_record, object_book
from test_ledger_backup_objects import files as tree_hashes

from china_stock_sim.common import evidence_objects
from china_stock_sim.ledger import backup_link_journal as journal
from china_stock_sim.ledger import backup_verification
from china_stock_sim.ledger import decision_evidence as cache
from china_stock_sim.ledger.backup_links import identity as link_identity
from china_stock_sim.ledger.backup_verification import _document_projection
from china_stock_sim.ledger.document_objects import document_layout
from china_stock_sim.ledger.evidence import document
from china_stock_sim.ledger.kernel import digest
from china_stock_sim.market import evidence as market_evidence
from china_stock_sim.market.evidence import _stamp as market_stamp
from china_stock_sim.market.repository import CorruptData, MarketRepository
from china_stock_sim.market.service import MarketDataService

assert object_book


def test_bulk_flood_cannot_evict_semantic_proof(object_book):
    book = object_book
    kind, key, files = seed(book, kind='strategy_index_binding')
    identity = cache._validation_key(book.root, kind, key)
    with cache.verification_scope(book.root, persist=True):
        for i in range(cache._BULK_CACHE_CAP + 60):
            ref = document(book.root, 'flood', {'i': i})
            _, info = cache.read_business_document(book.root, ref)
            cache.remember_validation(book.root, 'opaque_evidence_object', digest({'flood': i}), [info])
    assert identity in cache._VALIDATIONS
    bulk = [p for p in cache._VALIDATIONS.values() if p.get('kind') == 'opaque_evidence_object']
    assert len(bulk) <= cache._BULK_CACHE_CAP
    assert cache.cached_validation(book.root, kind, key)


def link_twice(book, files):
    for name in ('manual-alias-one', 'manual-alias-two'):
        batch, _ = linked(book, files, name=name)
        assert journal.append(book.root, batch) >= 1


def cold_rebind_count(book):
    clear_memory()
    with cache.verification_scope(book.root, persist=True):
        result = cache.rebind_verified_dependencies(book.root, [], journal=journal.load(book.root))
    return result['rebound']


def test_journal_chain_rebinds_across_two_writer_batches(object_book):
    book = object_book
    kind, key, files = seed(book, kind='strategy_decision')
    link_twice(book, files)
    assert not cache.cached_validation(book.root, kind, key)
    assert cold_rebind_count(book) >= 1
    clear_memory()
    assert cache.cached_validation(book.root, kind, key)


def test_witnessed_chain_bypasses_exhausted_rehash_budget(object_book):
    book = object_book
    kind, key, files = seed(book, kind='strategy_index_binding')
    link_twice(book, files)
    clear_memory()
    with cache.verification_scope(book.root, persist=True), cache.archive_unit_files(book.root):
        scope = cache._SCOPE.get()
        scope['archive_rehash_bytes'] = 64 * 1024 * 1024
        assert cache.cached_validation(book.root, kind, key)
        assert scope['metrics'].get('archive_witnessed_rebinds', 0) >= 1


def test_missing_journal_falls_back_cold(object_book):
    book = object_book
    kind, key, files = seed(book, kind='strategy_decision')
    linked(book, files, name='manual-alias-one')
    assert cold_rebind_count(book) == 0
    assert not cache.cached_validation(book.root, kind, key)


def test_tampered_source_rejects_journal_chain(object_book):
    book = object_book
    kind, key, files = seed(book, kind='strategy_decision')
    link_twice(book, files)
    path = book.root / files[0]['path']
    raw = path.read_bytes()
    path.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
    assert cold_rebind_count(book) == 0
    assert not cache.cached_validation(book.root, kind, key)


def test_ambiguous_chain_branch_rejected(object_book):
    book = object_book
    kind, key, files = seed(book, kind='strategy_decision')
    batch1, _ = linked(book, files, name='manual-alias-one')
    journal.append(book.root, batch1)
    record = journal.load(book.root)[0]
    forged = deepcopy(record)
    forged['new']['stamp'][4] += 1  # a second, conflicting hop from the same old stamp
    with open(book.root / journal.RELATIVE, 'ab') as stream:
        stream.write((json.dumps(forged, separators=(',', ':')) + '\n').encode())
    batch2, _ = linked(book, files, name='manual-alias-two')
    journal.append(book.root, batch2)
    assert cold_rebind_count(book) == 0


def test_projection_receipt_rebinds_without_detail_change(object_book):
    book = object_book
    ref = document(book.root, 'projection', {'x': 'y' * 100})
    rel, expected = ref['path'], ref['content_hash']
    with cache.verification_scope(book.root, persist=True):
        layout = document_layout(book.root, rel, expected)
        _document_projection(book.root, rel, expected, layout, False, True)
    key = digest([rel, expected, False])
    identity = cache._validation_key(book.root, 'backup_document_references', key)
    old = deepcopy(cache._receipt(book.root, identity))
    assert old is not None
    batch, _ = linked(book, old['dependencies'])
    result = rebind(book, batch)
    assert result['rebound'] == 1
    current = cache._receipt(book.root, identity)
    assert current['details'] == old['details']
    clear_memory()
    assert cache.cached_validation(book.root, 'backup_document_references', key)


def test_journal_roundtrip_and_damage_falls_back(object_book):
    book = object_book
    kind, key, files = seed(book)
    batch, _ = linked(book, files)
    assert journal.append(book.root, batch) >= 1
    records = journal.load(book.root)
    assert records and all(r['sha256'] == files[0]['sha256'] for r in records)
    bad = deepcopy(records[0])
    bad['new']['nlink'] = bad['old']['nlink'] + 2
    assert not journal._valid_record(bad)
    bad['new']['nlink'] = None
    assert not journal._valid_record(bad)
    with open(book.root / journal.RELATIVE, 'ab') as stream:
        stream.write(b'{"broken":')
    assert len(journal.load(book.root)) == len(records)


def market_source(**extra):
    return {'provider': 'fixture', 'fetched_at': '2026-10-28T18:30:00+08:00', **extra}


@pytest.mark.parametrize('limit', ['bytes', 'count'])
def test_source_memo_charges_replacements_and_evicts_by_recency(monkeypatch, limit):
    memo = market_evidence._SourceMemo()
    body = {'dependencies': ['中文路径'], 'stamp': (1, 2, 3, 4, 5), 'blob': None}
    memo.put('a', body)
    charge = memo.charged_bytes
    assert charge > market_evidence._source_size(body['dependencies'])
    assert market_evidence._source_size(1) == market_evidence._source_size(2**63)
    if limit == 'bytes':
        monkeypatch.setattr(market_evidence, '_SOURCE_MEMO_BYTES', 2 * charge)
    else:
        monkeypatch.setattr(market_evidence, '_SOURCE_MEMO_CAP', 2)
    memo.put('b', body)
    assert memo.charged_bytes == 2 * charge and memo.get('a') == body
    memo.put('c', body)
    assert list(memo) == ['a', 'c'] and memo.get('b') is None
    for _ in range(3):
        memo.put('a', 'short')
        assert charge < memo.charged_bytes < 2 * charge
        memo.put('a', body)
        assert memo.charged_bytes == 2 * charge
    assert list(memo) == ['c', 'a']
    monkeypatch.setattr(market_evidence, '_SOURCE_MEMO_BYTES', 2 * charge)
    for uncacheable in (object(), 'x' * (2 * charge)):
        memo.put('d', uncacheable)
        assert list(memo) == ['c', 'a'] and memo.charged_bytes == 2 * charge
        memo.put('c', uncacheable)
        assert list(memo) == ['a'] and memo.charged_bytes == charge
        memo.put('c', body)
        assert memo.get('a') == body
    memo.clear()
    assert not len(memo) and memo.charged_bytes == 0


@pytest.mark.parametrize('limit', [0, 8192, market_evidence._SOURCE_MEMO_BYTES])
def test_source_budget_preserves_recursive_export_and_rejection(tmp_path, monkeypatch, limit):
    root = tmp_path / 'facts'
    repo = MarketRepository(root)
    blob = evidence_objects.put_blob(root, b'%PDF-mock', encoding='bytes+zlib')
    leaf = repo.save_raw(market_source(rows=[]))
    child = repo.save_raw(market_source(dependencies=[leaf] * 200, disclosure_blob=blob))
    parent = repo.save_raw(market_source(dependencies=[child] * 200))
    batches = [repo.put('calendar', [{'date': day, 'is_trading_day': True}],
                        market_source(dependencies=[parent])) for day in
               ('2026-10-26', '2026-10-27', '2026-10-28')]
    reference = MarketDataService(root)
    monkeypatch.setattr(market_evidence, '_SOURCE_MEMO_BYTES', 0)
    expected = [json.dumps(reference.evidence_manifest([], observation_ids=b)) for b in batches]
    assert reference.repository._verified_sources.charged_bytes == 0
    monkeypatch.setattr(market_evidence, '_SOURCE_MEMO_BYTES', limit)
    service = MarketDataService(root)
    for i, batch in enumerate(batches[:2]):
        result = service.evidence_manifest([], observation_ids=batch)
        assert json.dumps(result) == expected[i]
        assert {leaf, child, parent, blob['_evidence_ref']['path']} <= {f['path'] for f in result['files']}
        next(row for row in result['files'] if row['path'] == leaf)['sha256'] = '0' * 64
        memo = service.repository._verified_sources
        assert memo is not reference.repository._verified_sources
        assert 0 <= memo.charged_bytes <= limit
        retained = {key[0] for key in memo}
        if limit == 8192:
            assert leaf in retained and not retained.intersection({child, parent})
        elif limit:
            assert {leaf, child, parent} <= retained
        else:
            assert not retained
    target = root / leaf
    raw, st = target.read_bytes(), target.stat()
    damaged = raw.replace(b'fixture', b'broken!')
    assert raw != damaged and len(raw) == len(damaged)
    target.chmod(0o600)
    target.write_bytes(damaged)
    target.chmod(stat.S_IMODE(st.st_mode))
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
    with monkeypatch.context() as cold:
        cold.setattr(market_evidence, '_SOURCE_MEMO_BYTES', 0)
        with pytest.raises(CorruptData) as expected_error:
            MarketDataService(root).evidence_manifest([], observation_ids=batches[2])
    with pytest.raises(CorruptData) as actual_error:
        service.evidence_manifest([], observation_ids=batches[2])
    assert actual_error.value.args == expected_error.value.args
    target.chmod(0o600)
    target.write_bytes(raw)
    assert json.dumps(service.evidence_manifest([], observation_ids=batches[2])) == expected[2]


def test_export_source_memo_hits_across_different_batch_keys(tmp_path, monkeypatch):
    repo = MarketRepository(tmp_path / 'facts')
    leaf = repo.save_raw(market_source(rows=[]))
    ids1 = repo.put('calendar', [{'date': '2026-10-28', 'is_trading_day': True}],
                    market_source(dependencies=[leaf]))
    snap1 = repo.freeze({'as_of': '2026-10-28'}, ids1)['snapshot_id']
    ids2 = repo.put('calendar', [{'date': '2026-10-29', 'is_trading_day': True}],
                    market_source(dependencies=[leaf]))
    snap2 = repo.freeze({'as_of': '2026-10-29'}, ids2)['snapshot_id']
    service = MarketDataService(repo.root)
    first = service.evidence_manifest([snap1])
    assert first['state'] == 'READY'
    assert any(k[0] == leaf for k in service.repository._verified_sources)
    original = Path.read_bytes

    def guarded(self):
        if self.name == Path(leaf).name:
            raise AssertionError('verified source leaf must not be re-read')
        return original(self)

    monkeypatch.setattr(Path, 'read_bytes', guarded)
    second = service.evidence_manifest([snap2])
    assert second['state'] == 'READY'
    assert leaf in {item['path'] for item in second['files']}


def test_manifest_reuse_accepts_witnessed_ctime_drift_only(tmp_path, monkeypatch):
    repo = MarketRepository(tmp_path / 'facts')
    leaf = repo.save_raw(market_source(rows=[]))
    ids = repo.put('calendar', [{'date': '2026-10-28', 'is_trading_day': True}],
                   market_source(dependencies=[leaf]))
    snap = repo.freeze({'as_of': '2026-10-28'}, ids)['snapshot_id']
    service = MarketDataService(repo.root)
    service.evidence_manifest([snap])
    service.evidence_manifest([snap])  # first reuse binds previous stamps
    key = next(iter(service.repository._verified_manifests))
    previous = service.repository._verified_manifests[key][3]
    members = service.repository._verified_manifests[key][2]
    idx = [i for i, (path, _) in enumerate(members) if path == leaf][0]
    old_stamp = list(previous[idx])
    mode = stat.S_IMODE((repo.root / leaf).lstat().st_mode)
    os.link(repo.root / leaf, tmp_path / 'alias-one.json')
    new_stamp = list(market_stamp(repo.root / leaf))
    record = {'source': leaf,
              'old': {'stamp': old_stamp, 'mode': mode, 'nlink': 1},
              'new': {'stamp': new_stamp, 'mode': mode, 'nlink': 2},
              'sha256': members[idx][1]}
    reads = []
    original = Path.read_bytes

    def counting(self):
        if self.name == Path(leaf).name:
            reads.append(1)
        return original(self)

    monkeypatch.setattr(Path, 'read_bytes', counting)
    witnessed = service.evidence_manifest([snap], verified_transitions=[record])
    assert witnessed['state'] == 'READY' and not reads
    os.link(repo.root / leaf, tmp_path / 'alias-two.json')
    unwitnessed = service.evidence_manifest([snap])
    assert unwitnessed['state'] == 'READY' and reads  # cold re-verification happened


def test_scope_raw_cache_shared_across_units(object_book):
    book = object_book
    ref = document(book.root, 'big', {'payload': 'x' * (17 * 1024 * 1024)})
    with cache.verification_scope(book.root, persist=False):
        cache.read_business_document(book.root, ref)
        scope = cache._SCOPE.get()
        assert len(scope['raw_cache']) == 1
        hits = scope['metrics']['cache_hits']
        cache.read_business_document(book.root, ref)
        assert scope['metrics']['cache_hits'] > hits
        # Large documents are CAS-archived: tamper the stored object, not the wrapper.
        layout = document_layout(book.root, ref['path'], ref['content_hash'])
        cas = book.root / layout['storage_dependencies'][0]['path']
        raw = cas.read_bytes()
        cas.chmod(0o644)
        cas.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
        with pytest.raises(cache.LedgerError):
            cache.read_business_document(book.root, ref)


def test_cold_verifier_shares_large_bytes_only_within_sealed_evidence(object_book, monkeypatch):
    from test_backup_verification_resume import cold

    book = object_book
    ref = document(book.root, 'large-archive', {'payload': 'x' * (17 * 1024 * 1024)})
    add_record(book, {'document': ref})
    saved = book.backup(label='manual')
    folder = book.root / 'data/backups/ledger' / saved['backup_id']
    before = tree_hashes(folder)
    cold(book, saved)
    original = backup_verification.strategy_integrity
    probes = []

    def strategy(root, db, *, unit, archive):
        assert root == folder / 'evidence'
        scope = cache._SCOPE.get()
        assert scope['root'] == str(root.resolve()) and not scope['persist']
        # Supply a real previously archived document to two different units.
        for _ in range(2):
            reads = scope['metrics']['bytes_read']
            with cache.archive_unit_files(root) as guarded:
                cache.read_business_document(root, ref)
                assert ref['path'] in guarded
            probes.append(scope['metrics']['bytes_read'] - reads)
        return original(root, db, unit=unit, archive=archive)

    monkeypatch.setattr(backup_verification, 'strategy_integrity', strategy)
    with cache.verification_scope(book.root, persist=True):
        cache.read_business_document(book.root, ref)
        outer = cache._SCOPE.get()
        assert book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'READY'
        assert cache._SCOPE.get() is outer
    assert len(probes) == 2 and probes[0] > 16 * 1024 * 1024 and probes[1] == 0
    assert tree_hashes(folder) == before


def test_rebind_index_follows_journal_in_one_scope(object_book, monkeypatch):
    book = object_book
    _, _, files = seed(book)
    first, _ = linked(book, files, name='link-first')
    journal.append(book.root, first)
    original = cache._journal_chains
    builds = []

    def build(rows):
        builds.append(len(rows))
        return original(rows)

    monkeypatch.setattr(cache, '_journal_chains', build)
    with cache.verification_scope(book.root, persist=True):
        initial = cache.scope_link_chains(book.root)
        assert initial and cache.scope_link_chains(book.root) is initial
        second, _ = linked(book, files, name='link-second')
        journal.append(book.root, second)
        changed = cache.scope_link_chains(book.root)
        assert changed != initial and cache.scope_link_chains(book.root) is changed
    assert len(builds) == 2 and builds[1] > builds[0]


def _source_batches(tmp_path, **payload):
    repo = MarketRepository(tmp_path / 'facts')
    leaf = repo.save_raw(market_source(**payload))
    batches = [repo.put('calendar', [{'date': day, 'is_trading_day': True}],
                        market_source(dependencies=[leaf])) for day in
               ('2026-10-26', '2026-10-27', '2026-10-28')]
    return MarketDataService(repo.root), leaf, batches


def _link_hop(tmp_path, path, leaf, number):
    before = link_identity(path)
    os.link(path, tmp_path / f'link-{number}')
    return {'source': leaf, 'old': before, 'new': link_identity(path),
            'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}


@pytest.mark.parametrize('defect', [None, 'ambiguous', 'missing', 'wrong_sha', 'wrong_path',
                                    'wrong_mode', 'wrong_count', 'invalid_count'])
def test_indexed_export_reuses_only_unique_authenticated_chain(tmp_path, monkeypatch, defect):
    service, leaf, batches = _source_batches(tmp_path, rows=[])
    path = service.repository.root / leaf
    first = service.evidence_manifest([], observation_ids=batches[0])
    item = next(i for i in first['files'] if i['path'] == leaf)
    expected = dict(item)
    item['sha256'] = '0' * 64  # An exported entry must not alias the private cache.
    hops = [_link_hop(tmp_path, path, leaf, n) for n in range(2)]
    if defect == 'ambiguous':
        hops.append(deepcopy(hops[0]))
    elif defect == 'missing':
        del hops[0]
    elif defect == 'wrong_sha':
        hops[1]['sha256'] = '0' * 64
    elif defect == 'wrong_path':
        hops[0]['source'] = 'other.json'
    elif defect == 'wrong_mode':
        hops[1]['new']['mode'] ^= 1
    elif defect == 'wrong_count':
        hops[1]['new']['nlink'] += 1
    elif defect == 'invalid_count':
        hops[0]['old']['nlink'] = 0
    original = Path.read_bytes
    reads = []

    def count(p):
        if p == path:
            reads.append(p)
        return original(p)

    monkeypatch.setattr(Path, 'read_bytes', count)
    result = service.evidence_manifest([], observation_ids=batches[1],
                                       verified_transitions=cache._journal_chains(hops))
    assert expected in result['files']
    assert len(reads) == int(defect is not None)
    if not defect:
        # Previous hops can leave the bounded journal after a successful handoff.
        latest = _link_hop(tmp_path, path, leaf, 2)
        reads.clear()
        result = service.evidence_manifest([], observation_ids=batches[2],
                                           verified_transitions=cache._journal_chains([latest]))
        assert expected in result['files'] and not reads


@pytest.mark.parametrize('missing', [True, False])
@pytest.mark.parametrize('limit', [0, 1, market_evidence._SOURCE_MEMO_BYTES])
def test_source_memo_does_not_bless_a_missing_or_tampered_child_blob(tmp_path, monkeypatch, missing, limit):
    monkeypatch.setattr(market_evidence, '_SOURCE_MEMO_BYTES', limit)
    root = tmp_path / 'facts'
    blob = evidence_objects.put_blob(root, b'%PDF-mock', encoding='bytes+zlib')
    service, _, batches = _source_batches(tmp_path, disclosure_blob=blob)
    first = service.evidence_manifest([], observation_ids=batches[0])
    target = root / blob['_evidence_ref']['path']
    assert blob['_evidence_ref']['path'] in {item['path'] for item in first['files']}
    if missing:
        target.unlink()
    else:
        raw = target.read_bytes()
        target.chmod(0o600)
        target.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
    with pytest.raises((ValueError, OSError)):
        service.evidence_manifest([], observation_ids=batches[1])


@pytest.mark.parametrize("defect", ["valid", "ambiguous", "tamper", "missing"])
def test_report_hardlink_recovery_requires_verified_chain(object_book, monkeypatch, defect):
    from china_stock_sim.reporting import proof_reuse

    root = object_book.root
    with cache.report_document_scope():
        kind, key, files = seed(object_book, compressed=True)
        link_twice(object_book, files)
        original = proof_reuse._verified_backup_file
        calls = []

        def checked(*args):
            calls.append(args[1])
            return original(*args)

        monkeypatch.setattr(proof_reuse, '_verified_backup_file', checked)
        if defect == 'missing':
            monkeypatch.setattr(journal, 'load', lambda root: [])
        if defect == 'ambiguous':
            hops = journal.load(root)
            monkeypatch.setattr(journal, 'load', lambda root: hops + hops)
        if defect == 'tamper':
            target = root / files[-1]['path']
            old = target.stat()
            raw = target.read_bytes()
            target.chmod(0o644)
            target.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
            os.utime(target, ns=(old.st_atime_ns, old.st_mtime_ns))
        with cache.verification_scope(root, persist=True) as metrics:
            ok = proof_reuse.ReportProofReuse().recover(root, kind, key, None)
            assert ok == (defect != 'tamper')
            assert bool(calls) == (defect != 'valid')
            if defect == 'valid':
                assert metrics['report_link_proof_hits'] == len(files)
            assert cache.cached_validation(root, kind, key, persistent_only=True) == ok


def test_compatibility_keys_are_scoped_and_unknown_releases_miss(monkeypatch):
    from china_stock_sim.ledger import validator_release

    current = cache.verification_identity()
    assert cache._validator_for('plan_decision') == current
    assert cache._validator_for('strategy_decision') == current
    for kind in ('backup_document_references', 'strategy_index_binding'):
        assert cache._validator_for(kind) == validator_release.COMPATIBLE_INVENTORY.get(current, current)
    monkeypatch.setattr(cache, 'verification_identity', lambda: 'a' * 64)
    for kind in ('strategy_index_binding', 'backup_document_references', 'strategy_decision'):
        assert cache._validator_for(kind) == 'a' * 64


def test_clone_pinned_rollback_snapshot_or_fallback(object_book, tmp_path):
    import sqlite3
    from contextlib import closing

    from china_stock_sim.ledger.store import readonly_connection
    source = object_book.settings.database
    target = tmp_path / 'snapshot.sqlite3'
    with closing(readonly_connection(source)) as db:
        assert not object_book._clone_workflow_database(db, source, target)
        db.execute('BEGIN')
        db.execute('SELECT * FROM accounts').fetchone()
        if not object_book._clone_workflow_database(db, source, target):
            object_book._copy_backup_database(db, target)
    assert source.stat().st_ino != target.stat().st_ino
    with closing(sqlite3.connect(source)) as db:
        db.execute('CREATE TABLE later_change(id)')
        db.commit()
        assert db.execute('PRAGMA journal_mode=WAL').fetchone()[0]=='wal'
        db.execute('BEGIN')
        db.execute('SELECT * FROM accounts').fetchone()
        assert not object_book._clone_workflow_database(db, source, tmp_path/'wal.sqlite3')
    with closing(readonly_connection(target)) as db:
        assert db.execute('PRAGMA quick_check').fetchone()[0]=='ok'
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='later_change'").fetchone()
