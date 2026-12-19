"""Budgeted archive verification resumes verified work, never financial mutations."""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_ledger_backup_objects import add_record, files, object_book

from china_stock_sim.common import evidence_objects
from china_stock_sim.ledger import backup_verification as verification
from china_stock_sim.ledger import decision_evidence, maintenance
from china_stock_sim.ledger.evidence import document
from china_stock_sim.ledger.kernel import digest

assert object_book


def cold(book, saved):
    decision_evidence._VALIDATIONS.clear()
    path = decision_evidence._receipt_path(book.root, decision_evidence._validation_key(
        book.root, maintenance.BACKUP_VALIDATION_KIND, digest(saved_manifest(book, saved))))
    path.unlink(missing_ok=True)


def saved_manifest(book, saved):
    return json.loads((book.root / saved['manifest']).read_bytes())


def archive(book):
    child = document(book.root, 'resume-tests', {'value': 'child'})
    parent = document(book.root, 'resume-tests', {'child': child})
    ref = evidence_objects.put_json(book.root, {'document': parent})
    add_record(book, {'evidence': ref})
    saved = book.backup(label='manual')
    assert saved['state'] == 'COMPLETE'
    cold(book, saved)
    return saved


def pause_once(monkeypatch, phase):
    original = verification.Progress.completed
    paused = []

    def complete(self):
        original(self)
        if self.phase == phase and not paused:
            paused.append(True)
            self.deadline = 0

    monkeypatch.setattr(verification.Progress, 'completed', complete)
    return paused


def alter_checkpoint(book, saved, function):
    path = verification._progress_path(book.root, saved['backup_id'])
    body = json.loads(path.read_bytes())['progress']
    function(body)
    raw = verification._encoded(body)
    path.write_text(json.dumps({'progress': json.loads(raw), 'sha256': hashlib.sha256(raw).hexdigest()}))


@pytest.mark.parametrize('phase', ['core', 'members', 'strategy', 'closure'])
def test_every_cold_phase_yields_and_resumes_without_rehashing_completed_database(object_book, monkeypatch, phase):
    book = object_book
    saved = archive(book)
    before = files(book.root / 'data/backups')
    pause_once(monkeypatch, phase)
    waiting = book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert waiting['state'] == 'WAITING' and waiting['budget_exhausted']
    assert waiting['verification_phase'] == phase
    assert waiting['verification_progress']['units_this_call'] >= 1
    verify_file = maintenance._verified_backup_file

    def only_remaining(folder, relative, expected=None):
        assert relative != 'ledger.sqlite3', 'completed database hashing repeated'
        return verify_file(folder, relative, expected)

    monkeypatch.setattr(maintenance, '_verified_backup_file', only_remaining)
    ready = book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert ready['state'] == 'READY', ready
    assert ready['verification_progress']['resumed']
    assert ready['verification_progress']['units_reused'] > 0
    assert not verification._progress_path(book.root, saved['backup_id']).exists()
    assert files(book.root / 'data/backups') == before


def test_final_boundary_waits_then_finishes_without_repeating_semantic_units(object_book, monkeypatch):
    book = object_book
    saved = archive(book)
    original = verification._check_graph
    first = []

    def finish_graph(state):
        original(state)
        if not first:
            first.append(True)
            progress[0].deadline = 0

    progress = []
    initialize = verification.Progress.__init__

    def remember(self, *args):
        initialize(self, *args)
        progress[:] = [self]

    monkeypatch.setattr(verification.Progress, '__init__', remember)
    monkeypatch.setattr(verification, '_check_graph', finish_graph)
    waiting = book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert waiting['state'] == 'WAITING' and waiting['verification_phase'] == 'final'
    monkeypatch.setattr(verification, 'read_business_document', lambda *a: pytest.fail('completed document reread'))
    assert book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'READY'


def test_resume_in_a_fresh_process_without_database_rehash(object_book, monkeypatch):
    saved = archive(object_book)
    pause_once(monkeypatch, 'strategy')
    assert object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'WAITING'
    script = '''
import json,sys
from china_stock_sim.config import load_settings
from china_stock_sim.ledger import LedgerService,maintenance
root,backup=sys.argv[1:]
original=maintenance._verified_backup_file
def check(folder,relative,expected=None):
    assert relative != 'ledger.sqlite3', 'database rehashed after process restart'
    return original(folder,relative,expected)
maintenance._verified_backup_file=check
print(json.dumps(LedgerService(load_settings(root)).verify_backup_step(backup,budget_seconds=60)))
'''
    result = subprocess.run([sys.executable, '-c', script, str(object_book.root), saved['backup_id']],
                            check=True, capture_output=True, text=True, timeout=30)
    ready = json.loads(result.stdout)
    assert ready['state'] == 'READY' and ready['verification_progress']['resumed']


@pytest.mark.parametrize('budget', [0, 0.0])
def test_zero_budget_is_zero_write_and_starts_no_archive_read(object_book, monkeypatch, budget):
    before = files(object_book.root)
    monkeypatch.setattr(verification, '_archive_header', lambda *a: pytest.fail('archive read started'))
    result = object_book.verify_backup_step('no-such-backup', budget_seconds=budget)
    assert result['state'] == 'WAITING' and result['budget_exhausted']
    assert files(object_book.root) == before


@pytest.mark.parametrize('budget', [True, False, -1, float('nan'), float('inf'), '1', None])
def test_invalid_budget_cannot_start_work(object_book, budget):
    before = files(object_book.root)
    assert object_book.verify_backup_step('x', budget_seconds=budget)['state'] == 'INVALID_INPUT'
    assert files(object_book.root) == before


@pytest.mark.parametrize('target', ['database', 'configuration', 'manifest', 'evidence', 'validator'])
def test_changed_dependency_or_validator_never_reuses_old_progress(object_book, monkeypatch, target):
    book = object_book
    saved = archive(book)
    pause_once(monkeypatch, 'strategy')
    assert book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'WAITING'
    folder = book.root / 'data/backups/ledger' / saved['backup_id']
    if target == 'validator':
        monkeypatch.setattr(verification, 'verification_identity', lambda: 'f' * 64)
        result = book.verify_backup_step(saved['backup_id'], budget_seconds=60)
        assert result['state'] == 'READY' and result['verification_progress']['resumed']  # same phase rules
        return
    path = {'database': folder / 'ledger.sqlite3',
            'configuration': folder / 'configuration/configs/default.toml',
            'manifest': folder / 'manifest.json',
            'evidence': folder / 'evidence' / saved['evidence']['files'][0]['path']}[target]
    stamp, raw = path.stat(), path.read_bytes()
    path.unlink()  # Do not damage the live immutable hard-link alias in this fixture.
    path.write_bytes(b'X' + raw[1:])
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'INTEGRITY_ERROR'


@pytest.mark.parametrize('damage', ['truncated', 'checksum', 'cursor', 'extra_unit'])
def test_bad_progress_loses_optimization_never_promotes_unfinished_work(object_book, monkeypatch, damage):
    book = object_book
    saved = archive(book)
    pause_once(monkeypatch, 'closure')
    assert book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'WAITING'
    path = verification._progress_path(book.root, saved['backup_id'])
    if damage == 'truncated':
        path.write_text('{')
    elif damage == 'checksum':
        value = json.loads(path.read_bytes())
        value['sha256'] = '0' * 64
        path.write_text(json.dumps(value))
    elif damage == 'cursor':
        alter_checkpoint(book, saved, lambda v: v['closure'].update(rowid=999999))
    else:
        alter_checkpoint(book, saved, lambda v: v['results'].update({'member:forged': {}}))
    result = book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    if damage in {'cursor', 'extra_unit'}:
        assert result['state'] == 'WAITING' and result['reason'] == 'BACKUP_PROGRESS_INVALID'
        result = book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert result['state'] == 'READY'


@pytest.mark.parametrize('kind', ['bytes', 'items', 'units', 'write'])
def test_checkpoint_limits_or_write_failure_do_not_make_archive_ready(object_book, monkeypatch, kind):
    saved = archive(object_book)
    pause_once(monkeypatch, 'members')
    if kind == 'bytes':
        monkeypatch.setattr(verification, 'MAX_PROGRESS_BYTES', 100)
    elif kind == 'items':
        monkeypatch.setattr(verification, 'MAX_PROGRESS_ITEMS', 2)
    elif kind == 'units':
        monkeypatch.setattr(verification, 'MAX_PROGRESS_UNITS', 1)
    else:
        monkeypatch.setattr(verification.Progress, 'save', lambda *a: (_ for _ in ()).throw(OSError()))
    result = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert result['state'] == 'WAITING'
    assert result['reason'] in {'BACKUP_PROGRESS_LIMIT', 'BACKUP_PROGRESS_UNAVAILABLE'}


def test_readonly_verification_never_creates_or_advances_checkpoint(object_book, monkeypatch):
    saved = archive(object_book)
    pause_once(monkeypatch, 'members')
    assert object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'WAITING'
    before = files(object_book.root)
    with decision_evidence.verification_scope(object_book.root, persist=True):
        assert object_book.verify_backup(saved['backup_id'])['state'] == 'READY'
    assert files(object_book.root) == before


def test_progress_lock_is_nonblocking_and_released_after_pause(object_book, monkeypatch):
    saved = archive(object_book)
    with verification._progress_lock(object_book.root):
        result = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
        assert result['state'] == 'WAITING' and result['reason'] == 'BACKUP_VERIFICATION_BUSY'
    pause_once(monkeypatch, 'members')
    assert object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'WAITING'
    assert object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'READY'


def test_restore_rejects_waiting_before_creating_tree_but_preserves_partial(object_book, monkeypatch, tmp_path):
    saved = archive(object_book)
    original = object_book.verify_backup
    monkeypatch.setattr(object_book, 'verify_backup', lambda _: {'state': 'WAITING'})
    target = tmp_path / 'waiting-restore'
    with pytest.raises(ValueError):
        object_book.restore_backup(saved['backup_id'], target)
    assert not target.exists()
    monkeypatch.setattr(object_book, 'verify_backup', original)
    path = object_book.root / saved['manifest']
    value = json.loads(path.read_bytes())
    value['state'] = value['evidence']['state'] = 'PARTIAL'
    value['evidence']['issues'] = [{'kind': 'MARKET_EVIDENCE_UNAVAILABLE'}]
    path.write_text(json.dumps(value))
    assert object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'PARTIAL'
    assert object_book.restore_backup(saved['backup_id'], tmp_path / 'partial-restore')['state'] == 'RESTORED_AUDIT_PARTIAL'


@pytest.mark.parametrize('failure', ['lock_open', 'checkpoint_path', 'checkpoint_read'])
def test_derived_progress_failures_wait_without_claiming_archive_damage(object_book, monkeypatch, failure):
    saved = archive(object_book)
    if failure == 'lock_open':
        original = verification.os.open

        def fail_lock(path, *args, **kwargs):
            if str(path).endswith('backup-progress.lock'):
                raise OSError('isolated lock failure')
            return original(path, *args, **kwargs)

        monkeypatch.setattr(verification.os, 'open', fail_lock)
    elif failure == 'checkpoint_path':
        monkeypatch.setattr(verification, '_progress_path',
                            lambda *a: (_ for _ in ()).throw(ValueError('unsafe derived path')))
    else:
        pause_once(monkeypatch, 'members')
        assert object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'WAITING'
        path = verification._progress_path(object_book.root, saved['backup_id'])
        original = verification.os.open

        def denied(candidate, *args, **kwargs):
            if candidate == path:
                raise PermissionError('isolated cache denial')
            return original(candidate, *args, **kwargs)

        monkeypatch.setattr(verification.os, 'open', denied)
    result = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert result['state'] == 'WAITING' and result['reason'] == 'BACKUP_PROGRESS_UNAVAILABLE'


def test_completed_proof_write_failure_retains_work_for_final_retry(object_book, monkeypatch):
    from china_stock_sim.ledger import backup_proofs

    saved = archive(object_book)
    assert object_book.verify_backup(saved['backup_id'])['state'] == 'READY'
    writer = backup_proofs._write
    monkeypatch.setattr(backup_proofs, '_write', lambda *a: (_ for _ in ()).throw(OSError('cache write')))
    first = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert first['state'] == 'READY'
    assert first['verification_progress']['completed_progress_retained']
    assert not first['verification_progress']['durable_proof']
    assert first['verification_progress']['progress_cleanup'] is None
    assert verification._progress_path(object_book.root, saved['backup_id']).is_file()
    monkeypatch.setattr(backup_proofs, '_write', writer)
    monkeypatch.setattr(maintenance, '_verified_backup_file', lambda *a: pytest.fail('completed physical unit repeated'))
    monkeypatch.setattr(verification, 'read_business_document', lambda *a: pytest.fail('completed semantic unit repeated'))
    second = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert second['state'] == 'READY' and second['verification_progress']['durable_proof']
    assert not verification._progress_path(object_book.root, saved['backup_id']).exists()


def test_readonly_memory_proof_does_not_skip_durable_step_publication(object_book, monkeypatch):
    saved = archive(object_book)
    before = files(object_book.root)
    assert object_book.verify_backup(saved['backup_id'])['state'] == 'READY'
    assert files(object_book.root) == before
    content = digest(saved_manifest(object_book, saved))
    assert decision_evidence.cached_validation(object_book.root, maintenance.BACKUP_VALIDATION_KIND, content)
    assert not decision_evidence.cached_validation(object_book.root, maintenance.BACKUP_VALIDATION_KIND,
                                                   content, persistent_only=True)
    completed = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert completed['state'] == 'READY'
    assert completed['verification_phase'] == 'complete'
    assert completed['verification_progress']['durable_proof']
    script = '''
import json,sys
from china_stock_sim.config import load_settings
from china_stock_sim.ledger import LedgerService,maintenance
def forbidden(*args,**kwargs):
    raise AssertionError('fresh process repeated cold verification')
maintenance._verified_backup_file=forbidden
maintenance._strategy_integrity=forbidden
maintenance._ledger_closure=forbidden
root,backup=sys.argv[1:]
print(json.dumps(LedgerService(load_settings(root)).verify_backup(backup)))
'''
    result = subprocess.run([sys.executable, '-c', script, str(object_book.root), saved['backup_id']],
                            check=True, capture_output=True, text=True, timeout=30)
    assert json.loads(result.stdout)['state'] == 'READY'


def test_ready_cache_cleanup_failure_does_not_turn_into_bad_archive(object_book, monkeypatch):
    saved = archive(object_book)
    assert object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'READY'
    monkeypatch.setattr(verification, '_progress_path',
                        lambda *a: (_ for _ in ()).throw(ValueError('cache path changed')))
    assert object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'READY'


@pytest.mark.parametrize('target', ['database', 'configuration', 'manifest', 'evidence'])
def test_change_after_last_semantic_unit_rejects_final_publication(object_book, monkeypatch, target):
    saved = archive(object_book)
    folder = object_book.root / 'data/backups/ledger' / saved['backup_id']
    original = verification.ledger_closure

    def changed(*args, **kwargs):
        answer = original(*args, **kwargs)
        path = {'database': folder / 'ledger.sqlite3',
                'configuration': folder / 'configuration/configs/default.toml',
                'manifest': folder / 'manifest.json',
                'evidence': folder / 'evidence' / saved['evidence']['files'][0]['path']}[target]
        raw, stat = path.read_bytes(), path.stat()
        path.unlink()
        path.write_bytes(b'X' + raw[1:])
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        return answer

    monkeypatch.setattr(verification, 'ledger_closure', changed)
    assert object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'INTEGRITY_ERROR'


@pytest.mark.parametrize('damage', ['missing_closure_key', 'null_core_unit', 'invalid_member_unit'])
def test_nested_checkpoint_shape_is_a_cache_failure_not_archive_damage(object_book, monkeypatch, damage):
    saved = archive(object_book)
    pause_once(monkeypatch, 'closure')
    assert object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'WAITING'

    def mutate(value):
        if damage == 'missing_closure_key':
            del value['closure']['table_index']
        elif damage == 'null_core_unit':
            value['results']['core:database'] = None
        else:
            key = next(k for k in value['results'] if k.startswith('member:'))
            value['results'][key]['storage_dependencies'] = None

    alter_checkpoint(object_book, saved, mutate)
    result = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert result['state'] == 'WAITING' and result['reason'] == 'BACKUP_PROGRESS_INVALID'
    assert object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'READY'


def test_positive_tiny_slice_advances_after_metadata_overhead_and_never_rehashes(object_book, monkeypatch):
    saved = archive(object_book)
    clock = [0.0]
    monkeypatch.setattr(verification, 'monotonic', lambda: clock[0])
    original_header, original_file = verification._archive_header, maintenance._verified_backup_file
    reads = []

    def costly_header(*args):
        value = original_header(*args)
        clock[0] += 1.0  # Mandatory replay already exceeds this positive slice.
        return value

    def counted(folder, relative, expected=None):
        reads.append(relative)
        return original_file(folder, relative, expected)

    monkeypatch.setattr(verification, '_archive_header', costly_header)
    monkeypatch.setattr(maintenance, '_verified_backup_file', counted)
    for _ in range(150):
        result = object_book.verify_backup_step(saved['backup_id'], budget_seconds=0.0001)
        if result['state'] == 'READY':
            break
        assert result['state'] == 'WAITING' and result['budget_exhausted']
        assert result['reason'] == 'BACKUP_VERIFICATION_BUDGET_EXHAUSTED'
        assert result['verification_progress']['units_this_call'] == 1
        assert result['verification_progress']['slice_overrun_ms'] > 0
    else:
        pytest.fail('positive budget never made forward progress')
    assert reads.count('ledger.sqlite3') == 1


@pytest.mark.parametrize('suffix', ['-wal', '-shm', '-journal'])
def test_unbound_sqlite_sidecar_rejects_even_hot_proof(object_book, suffix):
    saved = archive(object_book)
    assert object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'READY'
    folder = object_book.root / 'data/backups/ledger' / saved['backup_id']
    (folder / ('ledger.sqlite3' + suffix)).write_bytes(b'unbound state')
    assert object_book.verify_backup(saved['backup_id'])['state'] == 'INTEGRITY_ERROR'
    assert object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'INTEGRITY_ERROR'


def test_stable_metadata_change_rehashes_member_and_recovers_same_archive(object_book, monkeypatch):
    saved = archive(object_book)
    folder = object_book.root / Path(saved['manifest']).parent
    member = folder / 'evidence' / saved['evidence']['files'][0]['path']
    alias = object_book.root / 'test-alias'
    original = verification.ledger_closure
    checks = []

    def churn(*args, **kwargs):
        result = original(*args, **kwargs)
        os.link(member, alias)
        alias.unlink()
        return result

    monkeypatch.setattr(verification, 'ledger_closure', churn)
    for _ in range(2):
        waiting = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
        assert waiting['state'] == 'WAITING' and waiting['reason'] == 'BACKUP_EVIDENCE_CHANGED'
        assert not (folder / 'failure.json').exists()
    layout = maintenance.backup_member_layout

    def count(root, item, **kwargs):
        checks.append(item['path'])
        return layout(root, item, **kwargs)

    monkeypatch.setattr(maintenance, 'backup_member_layout', count)
    monkeypatch.setattr(verification, 'ledger_closure', original)
    result = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert result['state'] == 'READY'
    assert str(member.relative_to(folder / 'evidence')) in checks
    assert len(checks) < len(saved['evidence']['files'])
    assert object_book.verify_backup(saved['backup_id'])['state'] == 'READY'


def test_changed_evidence_on_capture_yields_and_resumes(object_book, monkeypatch):
    from china_stock_sim.ledger.kernel import EvidenceChanged

    versions = sorted([row['account_id'], row['account_revision'], row['report_revision']]
                      for account in object_book.settings.accounts
                      for row in [object_book.revision_state(account.id)])
    identity = 'daily-workflow-' + '1' * 64
    assert object_book.capture_workflow_backup(identity, versions)['state'] == 'READY'
    inventory = object_book._evidence_inventory

    def change(*args, **kwargs):
        raise EvidenceChanged('data/plans/example.json')

    monkeypatch.setattr(object_book, '_evidence_inventory', change)
    waiting = object_book.finish_workflow_backup(identity, deadline=verification.monotonic() + 60)
    assert waiting['state'] == 'WAITING' and waiting['backup_id'] == identity
    assert 'dependency_id' in waiting['verification_progress']
    assert object_book.pending_workflow_backups()[0]['backup_id'] == identity
    assert not (object_book.root / 'data/backups/ledger' / identity / 'failure.json').exists()
    monkeypatch.setattr(object_book, '_evidence_inventory', inventory)
    assert object_book.finish_workflow_backup(identity, deadline=verification.monotonic() + 60)['state'] == 'COMPLETE'
    assert object_book.verify_backup(identity)['state'] == 'READY'


def test_new_capture_with_late_proof_change_remains_pending(object_book, monkeypatch):
    from china_stock_sim.ledger.kernel import EvidenceChanged

    versions = sorted([a.id, row['account_revision'], row['report_revision']]
                      for a in object_book.settings.accounts for row in [object_book.revision_state(a.id)])
    identity = 'daily-workflow-' + '2' * 64
    assert object_book.capture_workflow_backup(identity, versions)['state'] == 'READY'
    proof = maintenance._remember_backup

    def unstable(*args, **kwargs):
        raise EvidenceChanged('manifest.json')

    monkeypatch.setattr(maintenance, '_remember_backup', unstable)
    pending = object_book.finish_workflow_backup(identity, deadline=verification.monotonic() + 60)
    assert pending['state'] == 'WAITING' and pending['backup_id'] == identity
    folder = object_book.root / 'data/backups/ledger' / identity
    assert (folder / 'capture.json').is_file() and not (folder / 'failure.json').exists()
    assert [row['backup_id'] for row in object_book.pending_workflow_backups()] == [identity]
    assert object_book.verify_backup(identity)['state'] != 'READY'
    monkeypatch.setattr(maintenance, '_remember_backup', proof)
    assert object_book.finish_workflow_backup(identity, deadline=verification.monotonic() + 60)['state'] == 'COMPLETE'
    assert object_book.verify_backup(identity)['state'] == 'READY'


def test_sleep_during_an_admitted_unit_yields_on_wake(object_book, monkeypatch):
    saved = archive(object_book)
    wall = [100.0]
    monkeypatch.setattr(verification, 'monotonic', lambda: 50.0)
    monkeypatch.setattr(verification, 'wall_time', lambda: wall[0])
    real = maintenance._verified_backup_file

    def sleep_during_hash(*args, **kwargs):
        result = real(*args, **kwargs)
        wall[0] += 950
        return result

    monkeypatch.setattr(maintenance, '_verified_backup_file', sleep_during_hash)
    result = object_book.verify_backup_step(saved['backup_id'], budget_seconds=897)
    assert result['state'] == 'WAITING'
    assert result['verification_progress']['units_this_call'] == 1
    assert result['verification_progress']['slice_overrun_ms'] == 53000
    monkeypatch.setattr(maintenance, '_verified_backup_file', real)
    assert object_book.verify_backup_step(saved['backup_id'], budget_seconds=897)['state'] == 'READY'


def test_typed_evidence_change_survives_original_policy_error_contract(object_book, monkeypatch):
    from china_stock_sim.ledger import account_policies
    from china_stock_sim.ledger.kernel import EvidenceChanged

    saved = archive(object_book)
    def changed(root, reference):
        raise EvidenceChanged(reference['path'])

    monkeypatch.setattr(account_policies, 'read_business_document', changed)
    result = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert result['state'] == 'WAITING' and result['reason'] == 'BACKUP_EVIDENCE_CHANGED'
    assert result['backup_id'] == saved['backup_id'] and result['verification_phase'] == 'strategy'
    assert len(result['verification_progress']['dependency_id']) == 64
    monkeypatch.undo()
    assert object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'READY'


def test_next_comparable_unit_uses_actual_cost_and_resumes(tmp_path, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(verification, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(verification, 'wall_time', lambda: clock[0])
    p = verification.Progress(tmp_path, 'manual-timing', 10, {'backup_id': 'manual-timing'})
    def verify():
        clock[0] += 6
        return True
    assert p.unit('strategy:first', verify)
    with pytest.raises(verification.Paused):
        p.unit('strategy:second', verify)
    assert clock[0] == 6 and p.units_this_call == 1
    # An unrelated cheap group can still proceed in another eligible stage.
    assert p.unit('core:database_structure', lambda: 4) == 4


@pytest.mark.parametrize('creation',[True,False])
@pytest.mark.parametrize('replacement',[True,False])
def test_invalid_segment_retirement_is_bound_to_the_failed_public_cursor(
        object_book,monkeypatch,creation,replacement):
    from china_stock_sim.ledger import backup_progress_segments as parts

    book=object_book
    if creation:
        bid='daily-workflow-'+digest('invalid-segment-at-finish')
        versions=sorted([a.id,book.revision_state(a.id)['account_revision'],
                         book.revision_state(a.id)['report_revision']] for a in book.settings.accounts)
        assert book.capture_workflow_backup(bid,versions)['state']=='READY'
        cursor=verification._progress_path(book.root,'create-'+bid)
    else:
        bid=archive(book)['backup_id']
        cursor=verification._progress_path(book.root,bid)
    cursor.parent.mkdir(parents=True,exist_ok=True)
    raw=parts.save(cursor,{'sample':'corrupt'},None)
    cursor.write_bytes(raw)
    tag=json.loads(raw)['manifest']['top']
    (parts.directory(cursor)/(tag+'.json')).write_bytes(b'physically-invalid')
    retire=parts.retire
    def replace_before_retirement(path,guard,**kw):
        assert path==cursor
        if replacement:
            cursor.write_bytes(b'later-cursor')
        return retire(path,guard,**kw)
    monkeypatch.setattr(parts,'retire',replace_before_retirement)
    result = (book.finish_workflow_backup(bid, deadline=verification.monotonic()+60) if creation
              else book.verify_backup_step(bid, budget_seconds=60))
    assert result['state']=='WAITING'
    assert result['reason']==('BACKUP_CREATION_RECHECK' if creation else 'BACKUP_PROGRESS_INVALID')
    if replacement:
        assert cursor.read_bytes()==b'later-cursor'
    else:
        assert not cursor.exists()
        assert (parts.directory(cursor)/'retired').is_file()


def test_six_capture_revisions_seal_and_restore_with_independent_progress(object_book, tmp_path, monkeypatch):
    import sqlite3
    from time import monotonic

    from test_ledger_trading import call

    book = object_book
    captures = []
    for index in range(6):
        result = call(book, 'record_step_result', {'step': f'capture-{index}',
                      'status': 'SUCCEEDED', 'effective_date': '2026-10-30'}, account='S1')
        assert result['state'] == 'APPLIED'
        with sqlite3.connect(book.settings.database) as db:
            versions = [[account, json.loads(data)['account_revision'], json.loads(data)['report_revision']]
                        for account, data in db.execute('select account_id,data from account_state order by account_id')]
        bid = 'daily-workflow-' + digest(versions)
        assert book.capture_workflow_backup(bid, versions)['state'] == 'READY'
        captures.append(bid)
    assert len(set(captures)) == len(captures)

    # Reach a real persisted unit boundary in each capture before finishing.
    before = verification.Progress.before
    def pause_after_two(progress, phase=None):
        before(progress, phase)
        if progress.units_this_call >= 2:
            raise verification.Paused
    with monkeypatch.context() as patch:
        patch.setattr(verification.Progress, 'before', pause_after_two)
        for bid in captures:
            result = book.finish_workflow_backup(bid, deadline=monotonic() + 60)
            assert result['state'] == 'WAITING'
            assert result['verification_progress']['units_this_call'] == 2
            assert result['verification_progress']['operation'] == 'capture_seal'
    for index, bid in enumerate(captures):
        finished = book.finish_workflow_backup(bid, deadline=monotonic() + 60)
        assert finished['state'] == 'COMPLETE'
        assert finished['verification_progress']['resumed']
        cold(book, finished)
        assert book.verify_backup_step(bid, budget_seconds=60)['state'] == 'READY'
        restored = tmp_path / f'restored-{index}'
        assert book.restore_backup(bid, restored)['state'] == 'RESTORED'
        with sqlite3.connect(restored / 'data/state/ledger.sqlite3') as db:
            ids = {json.loads(data).get('step') for (data,) in db.execute('select data from job_runs')}
            assert {i for i in ids if i and i.startswith('capture-')} == {f'capture-{i}' for i in range(index+1)}


def test_archive_original_reuse_binds_destination_and_rejects_changes(tmp_path):
    from types import SimpleNamespace
    calls = []
    row = {'id': 'item'}
    def verify(name, rule='a', raw=b'original'):
        root = tmp_path / name
        root.mkdir()
        (root / 'file').write_bytes(raw)
        member = maintenance._verified_backup_file(root, 'file')
        progress = SimpleNamespace(root=tmp_path, data={'binding': {'validator': rule}}, original_hits=0)
        archive = verification.ArchiveStrategy(root, progress, {'file': member}, 'db', set())
        def validate():
            calls.append(name)
            if raw != b'original':
                raise ValueError('invalid document')
            decision_evidence._unit_files(root, [member])
        with decision_evidence.archive_unit_files(root) as captured:
            archive.original('strategy_decisions', row, validate)
        assert captured == {'file': member['file_identity']}
        return progress.original_hits
    assert verify('first') == 0
    assert verify('second') == 1
    with pytest.raises(ValueError, match='invalid document'):
        verify('damaged', raw=b'corrupted')
    assert verify('rule', rule='b') == 0
    row['id'] = 'changed'
    assert verify('row') == 0
    assert calls == ['first', 'damaged', 'rule', 'row']


def test_seal_rebind_unchanged_bytes_and_drop_only_changed_original(tmp_path):
    import time
    folder = tmp_path / 'data/backups/ledger/test/evidence'
    folder.mkdir(parents=True)
    progress = verification.Progress(tmp_path, 'test', time.monotonic()+60, {'backup_id':'test'})
    data = progress.data
    data['seal_byte_checks'] = {}
    for name in ('one', 'two'):
        path = folder / name
        path.write_bytes(b'original')
        rel = str(path.relative_to(tmp_path))
        info = maintenance._verified_backup_file(tmp_path, rel)
        data['guards'][rel] = info['file_identity']
        data['seal_byte_checks'][rel] = [info['sha256'], info['file_identity']]
        data['results']['original:'+name] = {'paths':[rel]}
        progress.completed()
        os.link(path, tmp_path / name)
    progress.invalidate_changed()
    assert progress.rebound == 2 and progress.invalidated_units == 0
    (folder/'one').write_bytes(b'corrupted')
    progress.invalidate_changed()
    assert set(data['results']) == {'original:two'} and progress.invalidated_units == 1


def test_strategy_position_resumes_after_last_completed_row_and_handles_holes(tmp_path):
    import sqlite3
    from types import SimpleNamespace
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.execute('CREATE TABLE account_policies(account_id, id)')
    db.executemany('INSERT INTO account_policies VALUES (?,?)', [('a', str(n)) for n in range(4)])
    rows = verification.IndexRows(db, 'account_policies')
    data = {'binding': {'validator':'a'}, 'results':{}}
    progress = SimpleNamespace(root=tmp_path, data=data, reused=0, position_hits=0, before=lambda: None)
    archive = verification.ArchiveStrategy(tmp_path/'evidence', progress, {}, 'db', set())
    calls = []
    def visit(key):
        calls.append(key[1])
        if len(calls) == 3:
            raise verification.Paused
        name = 'format:'+key[1]
        data['results'][name] = True
        return name
    with pytest.raises(verification.Paused):
        archive.walk('format', rows, visit)
    progress.data = json.loads(json.dumps(data))
    data = progress.data
    archive.walk('format', rows, visit)
    assert calls == ['0','1','2','2','3'] and progress.position_hits == 2
    del data['results']['format:1']
    archive.walk('format', rows, visit)
    assert calls[-4:] == ['0','1','2','3']
    db.close()


def test_independent_archives_reuse_policy_but_reject_damaged_destination(object_book):
    book = object_book
    first = archive(book)
    result = book.verify_backup_step(first['backup_id'], budget_seconds=60)
    assert result['state'] == 'READY'
    add_record(book, {'value': 'new'}, identity='second-capture')
    second = book.backup(label='manual')
    assert second['backup_id'] != first['backup_id']
    cold(book, second)
    result = book.verify_backup_step(second['backup_id'], budget_seconds=60)
    assert result['state'] == 'READY'
    assert result['verification_progress']['original_proof_hits'] > 0
    folder = book.root / 'data/backups/ledger' / second['backup_id']
    with verification.closing(verification.readonly_connection(folder / 'ledger.sqlite3')) as db:
        rows = verification.IndexRows(db, 'account_policies')
        path = folder / 'evidence' / rows[next(iter(rows))]['document']['path']
    path.unlink()
    path.write_bytes(b'{}')
    cold(book, second)
    assert book.verify_backup_step(second['backup_id'], budget_seconds=60)['state'] == 'INTEGRITY_ERROR'
    assert book.verify_backup_step(first['backup_id'], budget_seconds=60)['state'] == 'READY'
