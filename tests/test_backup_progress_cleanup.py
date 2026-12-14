"""Explicit READY publication only reclaims verified progress for absent archives."""

import hashlib
import json
import os

import pytest
from test_backup_verification_resume import archive, pause_once
from test_ledger_backup_objects import object_book

from china_stock_sim.ledger import backup_verification as verification
from china_stock_sim.ledger.kernel import digest

assert object_book


def checkpoint(book, saved, backup_id):
    _, manifest, info = verification._archive_header(book, saved['backup_id'])
    binding = {'root': str(book.root.resolve()), 'backup_id': backup_id,
               'manifest_sha256': info['sha256'], 'manifest_digest': digest(manifest),
               'manifest_identity': info['file_identity'],
               'validator': verification.verification_identity()}
    progress = verification.Progress(book.root, backup_id, float('inf'), binding)
    progress.save()
    return progress.path


def rewrite(path, change):
    envelope = json.loads(path.read_bytes())
    change(envelope['progress'])
    raw = verification._encoded(envelope['progress'])
    envelope['sha256'] = hashlib.sha256(raw).hexdigest()
    path.write_bytes(verification._encoded(envelope))


def test_durable_ready_and_cached_step_remove_only_absent_archive_progress(object_book):
    saved = archive(object_book)
    stale = checkpoint(object_book, saved, 'daily-rotated-away')
    live = checkpoint(object_book, saved, 'manual-still-exists')
    live_archive = object_book.root / 'data/backups/ledger/manual-still-exists'
    live_archive.mkdir()
    live_bytes = live.read_bytes()
    ready = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert ready['state'] == 'READY' and not stale.exists()
    assert ready['verification_progress']['progress_cleanup']['deleted'] == 1
    assert live.read_bytes() == live_bytes and live_archive.is_dir()
    stale = checkpoint(object_book, saved, 'daily-next-rotated-away')
    cached = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert cached['verification_phase'] == 'cached' and not stale.exists()
    assert cached['verification_progress']['progress_cleanup']['deleted'] == 1
    assert live.read_bytes() == live_bytes


@pytest.mark.parametrize('fault', ['unknown_schema', 'wrong_root', 'wrong_id', 'checksum',
                                  'unknown_name', 'symlink', 'archive_symlink', 'oversized', 'permission'])
def test_unknown_unsafe_or_unreadable_cleanup_candidate_is_retained(object_book, monkeypatch, fault):
    saved = archive(object_book)
    path = checkpoint(object_book, saved, 'daily-retired')
    if fault == 'unknown_schema':
        rewrite(path, lambda value: value.update(schema=999))
    elif fault == 'wrong_root':
        rewrite(path, lambda value: value['binding'].update(root='/another-project'))
    elif fault == 'wrong_id':
        rewrite(path, lambda value: value['binding'].update(backup_id='../outside'))
    elif fault == 'checksum':
        path.write_bytes(path.read_bytes().replace(b'"sha256":"', b'"sha256":"0', 1))
    elif fault == 'unknown_name':
        path = path.rename(path.with_name('unrecognized.json'))
    elif fault == 'symlink':
        target = object_book.root / 'untouched-reference.json'
        path.rename(target)
        path.symlink_to(target)
    elif fault == 'archive_symlink':
        target = object_book.root / 'missing-outside-archive'
        (object_book.root / 'data/backups/ledger/daily-retired').symlink_to(target)
    elif fault == 'oversized':
        monkeypatch.setattr(verification, 'MAX_PROGRESS_BYTES', 1)
    elif fault == 'permission':
        original = verification.os.open

        def denied(candidate, *args, **kwargs):
            if candidate == path:
                raise PermissionError('isolated progress read denial')
            return original(candidate, *args, **kwargs)

        monkeypatch.setattr(verification.os, 'open', denied)
    raw = path.read_bytes()
    result = verification._cleanup_progress(object_book.root, float('inf'))
    assert result['deleted'] == 0 and result['errors'] == 1
    assert path.read_bytes() == raw


@pytest.mark.parametrize('change', ['archive_reappears', 'checkpoint_replaced'])
def test_cleanup_rechecks_archive_absence_and_candidate_identity(object_book, monkeypatch, change):
    saved = archive(object_book)
    path = checkpoint(object_book, saved, 'daily-retired')
    original = verification._absent_archive
    calls = []

    def race(root, backup_id):
        absent = original(root, backup_id)
        calls.append(backup_id)
        if len(calls) == 1:
            if change == 'archive_reappears':
                (root / 'data/backups/ledger' / backup_id).mkdir()
            else:
                replacement = path.with_suffix('.temporary')
                replacement.write_bytes(path.read_bytes())
                replacement.replace(path)
        return absent

    monkeypatch.setattr(verification, '_absent_archive', race)
    result = verification._cleanup_progress(object_book.root, float('inf'))
    assert result['deleted'] == 0 and path.is_file()


@pytest.mark.parametrize('timing', ['before_scan', 'after_read'])
def test_cleanup_budget_expiry_retains_candidate(object_book, monkeypatch, timing):
    saved = archive(object_book)
    path = checkpoint(object_book, saved, 'daily-retired')
    clock = [2 if timing == 'before_scan' else 0]
    monkeypatch.setattr(verification, 'monotonic', lambda: clock[0])
    if timing == 'after_read':
        original = verification.json.loads

        def costly_parse(*args, **kwargs):
            value = original(*args, **kwargs)
            clock[0] = 2
            return value

        monkeypatch.setattr(verification.json, 'loads', costly_parse)
    result = verification._cleanup_progress(object_book.root, 1)
    assert result['budget_exhausted'] and result['deleted'] == 0
    assert path.is_file()


@pytest.mark.parametrize('limit', ['files', 'bytes'])
def test_cleanup_candidate_and_read_byte_limits_are_bounded(object_book, monkeypatch, limit):
    saved = archive(object_book)
    paths = [checkpoint(object_book, saved, 'daily-retired-' + str(i)) for i in range(3)]
    if limit == 'files':
        monkeypatch.setattr(verification, 'MAX_PROGRESS_CLEANUP_FILES', 2)
    else:
        monkeypatch.setattr(verification, 'MAX_PROGRESS_CLEANUP_BYTES', paths[0].stat().st_size)
    result = verification._cleanup_progress(object_book.root, float('inf'))
    assert result['limit_reached']
    assert result['deleted'] == (2 if limit == 'files' else 1)
    assert sum(path.exists() for path in paths) == (1 if limit == 'files' else 2)


def test_readonly_and_waiting_never_run_progress_cleanup(object_book, monkeypatch):
    saved = archive(object_book)
    path = checkpoint(object_book, saved, 'daily-retired')
    monkeypatch.setattr(verification, '_cleanup_progress', lambda *a: pytest.fail('cleanup before durable READY'))
    assert object_book.verify_backup(saved['backup_id'])['state'] == 'READY'
    pause_once(monkeypatch, 'members')
    assert object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'WAITING'
    assert path.is_file()


def replace_with_fifo_on_open(monkeypatch, path):
    original = verification.os.open

    def replace_before_open(candidate, flags, *args, **kwargs):
        if candidate == path:
            assert flags & os.O_NONBLOCK
            path.unlink()
            os.mkfifo(path)
        return original(candidate, flags, *args, **kwargs)

    monkeypatch.setattr(verification.os, 'open', replace_before_open)


def test_progress_replaced_by_fifo_does_not_block_cleanup_open(object_book, monkeypatch):
    saved = archive(object_book)
    path = checkpoint(object_book, saved, 'daily-retired')
    replace_with_fifo_on_open(monkeypatch, path)
    result = verification._cleanup_progress(object_book.root, float('inf'))
    assert result['deleted'] == 0 and result['errors'] == 1
    assert path.is_fifo()
