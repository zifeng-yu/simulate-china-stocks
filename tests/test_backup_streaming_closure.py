"""Complete closure semantics without retaining all historical decoded bodies."""

import json
import sqlite3
import weakref
from contextlib import closing

import pytest
from test_ledger_backup_objects import add_record, object_book

from china_stock_sim.common import evidence_objects
from china_stock_sim.ledger import backup_verification as verification
from china_stock_sim.ledger import maintenance
from china_stock_sim.ledger.evidence import document
from china_stock_sim.ledger.kernel import canonical
from china_stock_sim.ledger.store import readonly_connection

assert object_book


def scan(book):
    with closing(readonly_connection(book.settings.database)) as db:
        return maintenance._ledger_closure(book.root, db)


def test_all_documents_verified_but_previous_decoded_bodies_released(object_book, monkeypatch):
    refs = [document(object_book.root, 'stream-tests', {'index': i, 'payload': 'x' * 16384})
            for i in range(80)]
    add_record(object_book, {'documents': refs})
    original, references, peak = verification.read_business_document, [], []

    class Body(dict):
        pass

    def tracked(*args):
        peak.append(sum(ref() is not None for ref in references))
        body, info = original(*args)
        tracked_body = Body(body)
        references.append(weakref.ref(tracked_body))
        return tracked_body, info

    monkeypatch.setattr(verification, 'read_business_document', tracked)
    result = scan(object_book)
    assert {r['path'] for r in refs} <= {r['path'] for r in result['files']}
    assert max(peak) <= 1
    assert all(ref() is None for ref in references)
    assert 'payload' not in json.dumps(result['files'])


def test_opaque_reference_can_later_require_expansion_and_child_closure(object_book, monkeypatch):
    proof = document(object_book.root, 'stream-tests', {'complete': True})
    # Put the opaque node first in deterministic path order, then discover its
    # expanded use from a later CAS node rather than merely testing two roots.
    for nonce in range(100):
        opaque = evidence_objects.put_json(object_book.root, {'document': proof, 'nonce': nonce})
        if opaque['_evidence_ref']['sha256'][0] < '8':
            break
    for nonce in range(100):
        later = evidence_objects.put_json(object_book.root, {'expanded': opaque, 'nonce': nonce})
        if later['_evidence_ref']['path'] > opaque['_evidence_ref']['path']:
            break
    assert later['_evidence_ref']['path'] > opaque['_evidence_ref']['path']
    add_record(object_book, {'original_record_ref': opaque, 'later': later})
    checked, expanded = [], []
    verify, read = evidence_objects.verify, evidence_objects.read_json

    def counted_verify(root, ref, **kwargs):
        checked.append(ref['_evidence_ref']['path'])
        return verify(root, ref, **kwargs)

    def counted_read(root, ref, **kwargs):
        expanded.append(ref['_evidence_ref']['path'])
        return read(root, ref, **kwargs)

    monkeypatch.setattr(evidence_objects, 'verify', counted_verify)
    monkeypatch.setattr(evidence_objects, 'read_json', counted_read)
    result = scan(object_book)
    assert opaque['_evidence_ref']['path'] in checked
    assert opaque['_evidence_ref']['path'] in expanded
    assert proof['path'] in {r['path'] for r in result['files']}


def test_conflicting_document_hash_is_rejected(object_book):
    proof = document(object_book.root, 'stream-tests', {'complete': True})
    add_record(object_book, {'a': proof, 'b': {**proof, 'content_hash': 'f' * 64}})
    with pytest.raises(ValueError, match='冲突'):
        scan(object_book)


def test_deep_document_chain_is_still_rejected(object_book):
    proof = document(object_book.root, 'stream-tests', {'end': True})
    for _ in range(65):
        proof = document(object_book.root, 'stream-tests', {'next': proof})
    add_record(object_book, {'proof': proof})
    with pytest.raises(ValueError, match='范围'):
        scan(object_book)


def test_cycle_in_reference_projection_is_rejected():
    state = verification._new_closure()
    state['visited_documents'] = {'a', 'b'}
    state['edges'] = {'a': ['b'], 'b': ['a']}
    with pytest.raises(ValueError, match='循环'):
        verification._check_graph(state)


@pytest.mark.parametrize('field', ['sha256', 'stored_sha256'])
def test_archive_cas_raw_and_stored_digest_checks_both_remain_required(object_book, field):
    ref = evidence_objects.put_json(object_book.root, {'value': 'test'})
    add_record(object_book, {'original_record_ref': ref})
    saved = object_book.backup(label='manual')
    folder = object_book.root / 'data/backups/ledger' / saved['backup_id']
    ref['_evidence_ref'][field] = 'f' * 64
    with sqlite3.connect(folder / 'ledger.sqlite3') as db:
        db.execute('UPDATE job_runs SET data=? WHERE id=?', (canonical({'original_record_ref': ref}), 'proof'))
    path = folder / 'manifest.json'
    manifest = json.loads(path.read_bytes())
    manifest['database_sha256'] = maintenance.file_hash(folder / 'ledger.sqlite3')
    path.write_text(json.dumps(manifest))
    assert object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'INTEGRITY_ERROR'


def test_later_cas_wave_may_legitimately_exceed_4096_total_documents(object_book):
    refs = [document(object_book.root, 'wave-tests', {'index': i}) for i in range(4200)]
    later = evidence_objects.put_json(object_book.root, {'documents': refs[2100:]})
    first = evidence_objects.put_json(object_book.root, {'documents': refs[:2100], 'later': later})
    add_record(object_book, {'evidence': first})
    result = scan(object_book)
    assert {r['path'] for r in refs} <= {r['path'] for r in result['files']}


@pytest.mark.parametrize('rowid', [-5, 0])
def test_existing_nonpositive_sqlite_rowids_are_not_skipped(object_book, rowid):
    proof = document(object_book.root, 'stream-tests', {'legacy': True})
    with sqlite3.connect(object_book.settings.database) as db:
        db.execute('INSERT INTO job_runs(rowid,id,account_id,data) VALUES(?,?,?,?)',
                   (rowid, 'legacy-row', 'S1', canonical({'proof': proof})))
    assert proof['path'] in {r['path'] for r in scan(object_book)['files']}


def test_creation_only_row_cache_binds_db_cursor_content_and_journal(object_book, tmp_path):
    import shutil
    from time import monotonic
    book = object_book
    add_record(book, {'field': 'captured-only'})
    capture = tmp_path / 'immutable.sqlite3'
    shutil.copyfile(book.settings.database, capture)
    binding = {'archive': 'daily-workflow-' + 'a' * 64, 'capture': 'c' * 64, 'rules': {}}
    module = verification
    progress = module.Progress(book.root, 'prefix-fixture', monotonic() + 60, binding)
    progress.bind_capture_rows(capture)
    with closing(readonly_connection(capture)) as db:
        db.execute('BEGIN')
        cold = module.ledger_closure(book.root, db, progress=progress)
    with closing(readonly_connection(capture)) as db:
        warm = module.ledger_closure(book.root, db, progress=progress)
    assert cold == warm
    assert progress.prefix_rows_reused == len(progress.data['closure']['rows']) > 0
    assert progress.prefix_bytes_hashed == 0
    module._CAPTURE_ROW_HASHES.clear()  # A separate process has no trusted row digests.
    progress.bind_capture_rows(capture)
    with closing(readonly_connection(capture)) as db:
        assert cold == module.ledger_closure(book.root, db, progress=progress)
    assert progress.prefix_rows_hashed > 0 and progress.prefix_bytes_hashed > 0
    # Saved progress cannot launder an edit to a row or omit an existing row.
    original = progress.data['closure']['rows'][0][2]
    progress.data['closure']['rows'][0][2] = '0' * 64
    with closing(readonly_connection(capture)) as db, pytest.raises(module.InvalidProgress):
        module.ledger_closure(book.root, db, progress=progress)
    progress.data['closure']['rows'][0][2] = original
    with sqlite3.connect(capture) as db:
        db.execute("UPDATE job_runs SET data='{}' WHERE id='proof'")
    with closing(readonly_connection(capture)) as db:
        assert progress.row_cache(db) is None
        with pytest.raises(module.InvalidProgress):
            module.ledger_closure(book.root, db, progress=progress)
    with closing(readonly_connection(capture)) as db:
        progress.bind_capture_rows(capture)
        assert progress.row_cache(db) is not None
        capture.with_name(capture.name + '-journal').touch()
        assert progress.row_cache(db) is None
