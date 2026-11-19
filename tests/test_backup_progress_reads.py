"""Progress and its lock reject special files and bound reads under replacement."""

import os

import pytest
from test_backup_progress_cleanup import checkpoint
from test_backup_verification_resume import archive
from test_ledger_backup_objects import object_book

from china_stock_sim.ledger import backup_verification as verification

assert object_book


@pytest.mark.parametrize('kind', ['fifo', 'directory', 'symlink', 'oversized'])
def test_initial_nonordinary_or_oversized_progress_waits_without_archive_damage(object_book, monkeypatch, kind):
    saved = archive(object_book)
    path = checkpoint(object_book, saved, saved['backup_id'])
    if kind == 'oversized':
        monkeypatch.setattr(verification, 'MAX_PROGRESS_BYTES', path.stat().st_size - 1)
    else:
        raw = path.read_bytes()
        path.unlink()
        if kind == 'fifo':
            os.mkfifo(path)
        elif kind == 'directory':
            path.mkdir()
        else:
            target = object_book.root / 'outside-progress.json'
            target.write_bytes(raw)
            path.symlink_to(target)
    result = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert result['state'] == 'WAITING'
    assert result['reason'] == ('BACKUP_PROGRESS_LIMIT' if kind == 'oversized'
                                else 'BACKUP_PROGRESS_UNAVAILABLE')
    assert path.exists()


@pytest.mark.parametrize('change', ['fifo', 'symlink', 'replace', 'grow'])
def test_progress_replaced_after_stat_before_open_is_unavailable(object_book, monkeypatch, change):
    saved = archive(object_book)
    path = checkpoint(object_book, saved, saved['backup_id'])
    raw = path.read_bytes()
    original = verification.os.open

    def race(candidate, flags, *args, **kwargs):
        if candidate == path:
            assert flags & os.O_NOFOLLOW and flags & os.O_NONBLOCK
            if change == 'grow':
                with path.open('ab') as stream:
                    stream.write(b'growth')
            else:
                path.unlink()
                if change == 'fifo':
                    os.mkfifo(path)
                elif change == 'symlink':
                    target = object_book.root / 'outside-progress.json'
                    target.write_bytes(raw)
                    path.symlink_to(target)
                else:
                    path.write_bytes(raw)
        return original(candidate, flags, *args, **kwargs)

    monkeypatch.setattr(verification.os, 'open', race)
    result = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert result['state'] == 'WAITING' and result['reason'] == 'BACKUP_PROGRESS_UNAVAILABLE'
    assert path.exists()


@pytest.mark.parametrize('change', ['grow_during_read', 'replace_after_read', 'read_error'])
def test_progress_descriptor_read_is_bounded_and_rechecks_identity(object_book, monkeypatch, change):
    saved = archive(object_book)
    path = checkpoint(object_book, saved, saved['backup_id'])
    raw = path.read_bytes()
    monkeypatch.setattr(verification, 'MAX_PROGRESS_BYTES', len(raw) + 10)
    inode = path.stat().st_ino
    original = verification.os.fdopen
    requested = []

    class Reader:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()

        def fileno(self):
            return self.stream.fileno()

        def read(self, size):
            requested.append(size)
            if change == 'read_error':
                raise OSError('isolated read failure')
            if change == 'grow_during_read':
                with path.open('ab') as output:
                    output.write(b'x' * 10000)
            result = self.stream.read(size)
            if change == 'replace_after_read':
                replacement = path.with_suffix('.temporary')
                replacement.write_bytes(raw)
                replacement.replace(path)
            return result

    def intercept(fd, *args, **kwargs):
        is_progress = os.fstat(fd).st_ino == inode
        stream = original(fd, *args, **kwargs)
        return Reader(stream) if is_progress else stream

    monkeypatch.setattr(verification.os, 'fdopen', intercept)
    result = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert result['state'] == 'WAITING' and result['reason'] == 'BACKUP_PROGRESS_UNAVAILABLE'
    assert requested == [len(raw) + 1]
    assert path.is_file()


@pytest.mark.parametrize('kind', ['fifo', 'directory', 'symlink'])
def test_nonordinary_lock_is_unavailable_before_archive_read(object_book, monkeypatch, kind):
    saved = archive(object_book)
    path = object_book.root / 'data/state/verification/backup-progress.lock'
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == 'fifo':
        os.mkfifo(path)
    elif kind == 'directory':
        path.mkdir()
    else:
        target = object_book.root / 'unrelated-lock-file'
        target.write_text('untouched')
        path.symlink_to(target)
    monkeypatch.setattr(verification, '_archive_header', lambda *a: pytest.fail('unsafe lock accepted'))
    result = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert result['state'] == 'WAITING' and result['reason'] == 'BACKUP_PROGRESS_UNAVAILABLE'
    assert path.exists()


def test_lock_replaced_by_fifo_before_open_is_nonblocking_and_unavailable(object_book, monkeypatch):
    saved = archive(object_book)
    path = object_book.root / 'data/state/verification/backup-progress.lock'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    original = verification.os.open

    def replace(candidate, flags, *args, **kwargs):
        if candidate == path:
            assert flags & os.O_NONBLOCK
            path.unlink()
            os.mkfifo(path)
        return original(candidate, flags, *args, **kwargs)

    monkeypatch.setattr(verification.os, 'open', replace)
    monkeypatch.setattr(verification, '_archive_header', lambda *a: pytest.fail('unsafe lock accepted'))
    result = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert result['state'] == 'WAITING' and result['reason'] == 'BACKUP_PROGRESS_UNAVAILABLE'
    assert path.is_fifo()
