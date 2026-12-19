"""Cross-capture continuation after verified hardlink creation and retention."""
import hashlib
import json
import os
import sqlite3
from time import monotonic

import pytest
from test_ledger_backup_objects import add_record, object_book

from china_stock_sim.common import evidence_objects
from china_stock_sim.ledger import (
    archive_rules,
    backup_link_journal,
    decision_evidence,
    maintenance,
)
from china_stock_sim.ledger import backup_verification as bv
from china_stock_sim.ledger.backup_checkpoint_links import PendingCheckpointLinks
from china_stock_sim.ledger.backup_links import VerifiedLinkBatch, identity
from china_stock_sim.ledger.kernel import digest

assert object_book


def capture(book, name):
    bid = 'daily-workflow-' + digest(name)
    versions = [[a.id, book.revision_state(a.id)['account_revision'],
                 book.revision_state(a.id)['report_revision']] for a in book.settings.accounts]
    assert book.capture_workflow_backup(bid, sorted(versions))['state'] == 'READY'
    return bid


def finish(book, bid):
    return book.finish_workflow_backup(bid, deadline=monotonic() + 60)


def checkpoint(root, bid):
    return json.loads(bv._progress_path(root, 'create-' + bid).read_bytes())['progress']


@pytest.fixture
def book_with_originals(object_book):
    for i in range(4):
        ref = evidence_objects.put_blob(object_book.root, str(i).encode())
        add_record(object_book, {'original_record_ref': ref}, str(i))
    return object_book


def limit_new_copies(monkeypatch, remaining):
    original = bv.Progress.unit

    def unit(progress, key, action):
        bid = progress.data['binding'].get('archive')
        if bid in remaining and key.startswith('copy:') and key not in progress.data['results']:
            if remaining[bid] == 0:
                raise bv.Paused
            remaining[bid] -= 1
        return original(progress, key, action)

    monkeypatch.setattr(bv.Progress, 'unit', unit)


@pytest.fixture
def sliced_decision(object_book, monkeypatch):
    """One receipt spans members copied by different invocations of the writer."""
    book = object_book
    files = [maintenance._verified_backup_file(book.root, str(path.relative_to(book.root)))
             for path in (book.root / 'data/plans/policies').glob('*.json')]
    key = digest(['sliced', files])
    with decision_evidence.verification_scope(book.root, persist=True):
        decision_evidence.remember_validation(book.root, 'strategy_decision', key, files)
    bid = capture(book, 'sliced')
    remaining = {bid: 1}
    limit_new_copies(monkeypatch, remaining)
    return book, bid, remaining, key


def test_sliced_copy_records_each_verified_hop_once_and_rebinds_at_seal(sliced_decision):
    book, bid, remaining, key = sliced_decision
    for allowance, expected in ((1, 1), (0, 1), (1, 2)):
        remaining[bid] = allowance
        assert finish(book, bid)['reason'] == 'BACKUP_ARCHIVE_IN_PROGRESS'
        hops = backup_link_journal.load(book.root)
        assert len(hops) == expected
        assert not decision_evidence.cached_validation(book.root, 'strategy_decision', key)
    del remaining[bid]
    assert finish(book, bid)['state'] == 'COMPLETE'
    hops = backup_link_journal.load(book.root)
    assert len(hops) == len({item['source'] for item in hops}) == len(book.settings.accounts)
    decision_evidence._VALIDATIONS.clear()
    assert decision_evidence.cached_validation(book.root, 'strategy_decision', key)
    assert book.verify_backup(bid)['state'] == 'READY'


def test_sliced_copy_failed_journal_only_loses_optimization(sliced_decision, monkeypatch):
    book, bid, remaining, key = sliced_decision
    calls = []

    def fail_append(root, batch):
        calls.append(len(batch.records))
        raise OSError('journal unavailable')

    with monkeypatch.context() as patch:
        patch.setattr(backup_link_journal, 'append', fail_append)
        assert finish(book, bid)['reason'] == 'BACKUP_ARCHIVE_IN_PROGRESS'
    assert calls == [1]
    del remaining[bid]
    assert finish(book, bid)['state'] == 'COMPLETE'
    assert not decision_evidence.cached_validation(book.root, 'strategy_decision', key)
    assert book.verify_backup(bid)['state'] == 'READY'


def test_sliced_copy_changed_bytes_cannot_reuse_witness(sliced_decision):
    book, bid, remaining, key = sliced_decision
    assert finish(book, bid)['reason'] == 'BACKUP_ARCHIVE_IN_PROGRESS'
    hops = backup_link_journal.load(book.root)
    assert len(hops) == 1
    path = book.root / hops[0]['source']
    old = path.stat()
    path.write_bytes(b'X' * old.st_size)
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    with decision_evidence.verification_scope(book.root, persist=True):
        decision_evidence.rebind_verified_dependencies(book.root, [], journal=hops)
    assert not decision_evidence.cached_validation(book.root, 'strategy_decision', key)
    del remaining[bid]
    with pytest.raises(ValueError, match='备份策略关系与原件不一致'):
        finish(book, bid)
    assert not (book.root / 'data/backups/ledger' / bid / 'manifest.json').exists()


def test_sliced_copy_does_not_record_failed_copy_or_hide_error(sliced_decision, monkeypatch):
    book, bid, remaining, key = sliced_decision
    del remaining[bid]
    original = maintenance._copy_evidence

    def fail_after_link(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError('copy failed')

    monkeypatch.setattr(maintenance, '_copy_evidence', fail_after_link)
    with pytest.raises(OSError, match='copy failed'):
        finish(book, bid)
    assert not backup_link_journal.load(book.root)
    assert not decision_evidence.cached_validation(book.root, 'strategy_decision', key)


def test_two_real_captures_keep_closure_and_destination_through_slice_and_seal(book_with_originals, monkeypatch, tmp_path):
    book = book_with_originals
    peer = capture(book, 'peer')
    add_record(book, {'extra': 'independent record'}, 'writer-only')
    writer = capture(book, 'writer')
    blocked = {peer: 1, writer: 1}
    limit_new_copies(monkeypatch, blocked)
    assert finish(book, peer)['reason'] == 'BACKUP_ARCHIVE_IN_PROGRESS'
    before = checkpoint(book.root, peer)
    assert before['closure']['files'] and any(k.startswith('copy:') for k in before['results'])
    # The writer now yields mid-copy, and then finishes its remaining files.
    assert finish(book, writer)['reason'] == 'BACKUP_ARCHIVE_IN_PROGRESS'
    mid = checkpoint(book.root, peer)
    assert before['guards'] != mid['guards']
    del blocked[writer]
    assert finish(book, writer)['state'] == 'COMPLETE'
    after = checkpoint(book.root, peer)
    assert mid['guards'] != after['guards']
    for p in (mid, after):
        assert p['completed_units'] == before['completed_units']
        assert p['closure']['visited_documents'] == before['closure']['visited_documents']
        assert p['results'].keys() == before['results'].keys()
        assert p['closure']['rows'] == before['closure']['rows']
    for path, item in after['closure']['files'].items():
        assert item['file_identity'] == after['guards'][path]
    del blocked[peer]
    done = finish(book, peer)
    assert done['state'] == 'COMPLETE' and done['database_sha256'] != json.loads(
        (book.root/'data/backups/ledger'/writer/'manifest.json').read_bytes())['database_sha256']
    for bid in (peer, writer):
        assert book.verify_backup(bid)['state'] == 'READY'
        target = tmp_path/('restored-' + bid)
        book.restore_backup(bid, target)
        with sqlite3.connect(target/book.settings.database.relative_to(book.root)) as db:
            count = db.execute("SELECT COUNT(*) FROM job_runs WHERE id='writer-only'").fetchone()[0]
        assert count == int(bid == writer)


def peer_cursor(root, paths):
    bid = 'daily-workflow-' + digest('peer cursor')
    folder = root/'data/backups/ledger'/bid
    folder.mkdir(parents=True)
    capture_data = {'backup_id': bid, 'versions': [], 'database_sha256': digest('snapshot')}
    (folder/'capture.json').write_text(json.dumps(capture_data))
    bound = {'capture': digest(capture_data), 'archive': bid, 'rules': archive_rules.creation_rules()}
    p = bv.Progress(root, 'create-' + bid, monotonic() + 60, bound)
    closure = bv._new_closure()
    p.data['closure'] = closure
    for path in paths:
        full = root/path
        info = {'path': path, 'sha256': hashlib.sha256(full.read_bytes()).hexdigest(),
                'file_identity': identity(full)['stamp']}
        bv._add_file(closure, info, root, p)
        p.data['results']['original:' + digest(path)] = {'paths': [path]}
    p.data['results']['export:' + digest('batch')] = {'state': 'READY', 'snapshot_ids': [],
        'observation_ids': [], 'files': list(closure['files'].values())}
    p.data['completed_units'] = 2484
    p.save()
    return bid, bound


def population(root):
    rel = 'data/plans/frozen/' + digest('file') + '.json'
    src = root/rel
    src.parent.mkdir(parents=True)
    src.write_bytes(b'frozen-original')
    return rel, src


def test_retention_only_link_rebinds_nested_receipts_without_source_reread(tmp_path):
    root = tmp_path
    rel, src = population(root)
    expired = root/'data/backups/ledger/daily-old'
    dst = expired/'evidence'/rel
    dst.parent.mkdir(parents=True)
    os.link(src, dst)
    peer, bound = peer_cursor(root, [rel])
    peers = PendingCheckpointLinks(root, 'daily-writer')
    batch = VerifiedLinkBatch(root)
    hashed = []
    def checksum(path):
        hashed.append(path)
        return maintenance.file_hash(path)
    batch.remove_backup(expired, checksum, watched=peers.retention_anchors())
    assert hashed == [src]  # Reuses the digest from the bound checkpoint before unlink.
    assert peers.publish(batch) == {'checkpoints': 1, 'guards': 1, 'skipped': 0}
    resumed = bv.Progress(root, 'create-' + peer, monotonic() + 60, bound)
    assert resumed.invalidation is None and resumed.data['completed_units'] == 2484
    expected = identity(src)['stamp']
    assert resumed.data['closure']['files'][rel]['file_identity'] == expected
    assert resumed.data['results']['export:' + digest('batch')]['files'][0]['file_identity'] == expected


@pytest.mark.parametrize('fault', ['untracked', 'mutated', 'replaced', 'symlink', 'crash', 'cas', 'bad_hash',
                                   'broken_checkpoint', 'wrong_capture'])
def test_unproven_transition_never_authorizes_reuse(tmp_path, monkeypatch, fault):
    root = tmp_path
    rel, src = population(root)
    peer, bound = peer_cursor(root, [rel])
    peers = PendingCheckpointLinks(root, 'writer')
    if fault == 'cas':
        peers.retention_anchors()  # Simulate a concurrently replaced checkpoint before publication.
    old = identity(src)
    alias = root/'alias'
    os.link(src, alias)
    batch = VerifiedLinkBatch(root)
    if fault != 'untracked':
        batch.linked(src, old, identity(src), hashlib.sha256(src.read_bytes()).hexdigest())
    path = bv._progress_path(root, 'create-' + peer)
    if fault == 'mutated':
        stat = src.stat()
        src.write_bytes(b'X' * stat.st_size)
        os.utime(src, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    elif fault == 'replaced':
        src.unlink()
        src.write_bytes(alias.read_bytes())
    elif fault == 'symlink':
        src.unlink()
        src.symlink_to(alias)
    elif fault == 'crash':
        monkeypatch.setattr(bv, '_write_checkpoint', lambda *args: (_ for _ in ()).throw(OSError()))
    elif fault == 'cas':
        raw = path.read_bytes()
        path.unlink()
        path.write_bytes(raw)
    elif fault in ('bad_hash', 'wrong_capture'):
        data = json.loads(path.read_bytes())['progress']
        if fault == 'bad_hash':
            data['closure']['files'][rel]['sha256'] = digest('wrong')
        else:
            data['binding']['capture'] = digest('other')
        bv._write_checkpoint(path, data, lambda: None)
    elif fault == 'broken_checkpoint':
        path.write_bytes(b'broken')
    prev = path.read_bytes()
    assert peers.publish(batch)['guards'] == 0
    assert path.read_bytes() == prev
    r = bv.Progress(root, 'create-' + peer, monotonic() + 60, bound)
    assert r.invalidation and r.data['completed_units'] < 2484
    if r.invalidation == 'BACKUP_DEPENDENCIES_RECHECKING':
        assert r.summary()['dependency_samples'][0]['path'] == rel


def test_other_changed_guard_still_invalidates_after_partial_handoff(tmp_path):
    root = tmp_path
    rel, src = population(root)
    other = 'data/plans/frozen/' + digest('other') + '.json'
    (root/other).write_bytes(b'another plan')
    bid, bound = peer_cursor(root, [rel, other])
    peers = PendingCheckpointLinks(root, 'writer')
    before = identity(src)
    os.link(src, root/'linked')
    batch = VerifiedLinkBatch(root)
    batch.linked(src, before, identity(src), maintenance.file_hash(src))
    (root/other).write_bytes(b'changed plan')
    assert peers.publish(batch)['guards'] == 1
    resumed = bv.Progress(root, 'create-' + bid, monotonic() + 60, bound)
    assert resumed.invalidation == 'BACKUP_DEPENDENCIES_RECHECKING'
    assert resumed.summary()['changed_dependency_count'] == 1
    assert resumed.summary()['dependency_samples'][0]['path'] == other
    assert 'original:' + digest(rel) in resumed.data['results']
    assert 'original:' + digest(other) not in resumed.data['results']


def test_handoff_failure_does_not_unseal_writer_or_trust_peer(object_book, monkeypatch):
    book = object_book
    ref = evidence_objects.put_blob(book.root, b'same file')
    add_record(book, {'original_record_ref': ref})
    bid, bound = peer_cursor(book.root, [ref['_evidence_ref']['path']])
    monkeypatch.setattr(PendingCheckpointLinks, 'publish',
                        lambda *args: (_ for _ in ()).throw(OSError('simulated interruption')))
    full = book.backup(label='manual')
    assert full['state'] == 'COMPLETE' and book.verify_backup(full['backup_id'])['state'] == 'READY'
    peer = bv.Progress(book.root, 'create-' + bid, monotonic() + 60, bound)
    assert peer.invalidation and peer.data['completed_units'] < 2484


def test_sealed_peer_stays_recoverable_through_writer_pause_and_restart(book_with_originals, monkeypatch):
    book = book_with_originals
    first = capture(book, 'already sealed')
    assert finish(book, first)['state'] == 'COMPLETE'
    second = capture(book, 'other writer')
    blocked = {second: 2}
    limit_new_copies(monkeypatch, blocked)
    assert finish(book, second)['reason'] == 'BACKUP_ARCHIVE_IN_PROGRESS'
    from china_stock_sim.ledger import decision_evidence as cache
    cache._VALIDATIONS.clear()
    with monkeypatch.context() as checks:
        checks.setattr(bv, '_verify_archive', lambda *a: pytest.fail('replayed a sealed ledger'))
        with cache.verification_scope(book.root, persist=True) as metrics:
            assert book.verify_backup_step(first, budget_seconds=60)['state'] == 'READY'
            assert metrics.get('backup_recheck_bytes', 0) > 0
        cache._VALIDATIONS.clear()
        assert book.verify_backup(first)['state'] == 'READY'
    del blocked[second]
    assert finish(book, second)['state'] == 'COMPLETE'
    for bid in (first, second):
        assert book.verify_backup_step(bid, budget_seconds=60)['state'] == 'READY'
        assert book.verify_backup(bid)['state'] == 'READY'


def test_automatic_seal_defers_rotation_and_preserves_members_from_previous_slice(book_with_originals, monkeypatch, tmp_path):
    from datetime import timedelta

    book = book_with_originals
    start = book._now()
    for index in range(30):
        book.clock = lambda index=index: start + timedelta(minutes=index)
        assert book.backup(label='daily')['state'] == 'COMPLETE'
    book.clock = lambda: start + timedelta(minutes=31)
    bid = capture(book, 'writer crosses rotation')
    blocked = {bid: 2}
    limit_new_copies(monkeypatch, blocked)
    assert finish(book, bid)['reason'] == 'BACKUP_ARCHIVE_IN_PROGRESS'
    del blocked[bid]
    result = finish(book, bid)
    assert result['state'] == 'COMPLETE', result
    assert book.verify_backup_step(bid, budget_seconds=60)['state'] == 'READY'
    assert book.restore_backup(bid, tmp_path/'rotation-restore')['state'].startswith('RESTORED')
    # Scheduled seals may not prune the prior points before a weekly restore drill.
    assert len(list((book.root/'data/backups/ledger').glob('daily-*'))) == 31
