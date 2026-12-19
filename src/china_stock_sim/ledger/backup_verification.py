"""Bounded archive verification and explicit, derived-only resumable progress.

A checkpoint is not a successful archive proof. It binds completed work to one
unchanged archive image; publication still checks every required unit and guard.
"""

import fcntl
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import tempfile
from collections import OrderedDict, deque
from collections.abc import Mapping
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path
from time import monotonic
from time import time as wall_time

from china_stock_sim.common import evidence_objects, validator_sources
from china_stock_sim.config import local_path
from china_stock_sim.ledger import backup_progress_segments, backup_proofs
from china_stock_sim.ledger.archive_rules import retained_progress
from china_stock_sim.ledger.backup_links import identity as regular_identity
from china_stock_sim.ledger.backup_links import owned_regular
from china_stock_sim.ledger.decision_evidence import (
    _unit_files,
    archive_unit_files,
    business_references,
    cached_validation,
    read_business_document,
    remember_validation,
    validation_details,
    verification_identity,
    verification_scope,
)
from china_stock_sim.ledger.document_objects import document_layout, file_identity
from china_stock_sim.ledger.kernel import (
    EvidenceChanged,
    LedgerError,
    canonical,
    digest,
    reject_credentials,
)
from china_stock_sim.ledger.schema import check_schema, tables_for_version, validate_accounts
from china_stock_sim.ledger.store import readonly_connection
from china_stock_sim.market.contracts import aware_time, session_date
from china_stock_sim.runtime.recording import stage

PROGRESS_SCHEMA = 1
MAX_PROGRESS_BYTES = 32 * 1024 * 1024
MAX_PROGRESS_ITEMS = 2_000_000
MAX_PROGRESS_UNITS = 250_000
MAX_PROGRESS_CLEANUP_FILES = 32
MAX_PROGRESS_CLEANUP_BYTES = 64 * 1024 * 1024


_FIRST_UNIT_WINDOW = ContextVar('backup_first_unit_window', default=None)


@contextmanager
def first_unit_window(ordinary_seconds, hard_deadline):
    """One indivisible first unit may borrow only within the independently checked business horizon."""
    token = _FIRST_UNIT_WINDOW.set((ordinary_seconds, hard_deadline))
    try:
        yield
    finally:
        _FIRST_UNIT_WINDOW.reset(token)


class Paused(Exception):
    """An expected cooperative yield, never an integrity failure."""


class ProgressUnavailable(Exception):
    pass


class InvalidProgress(ProgressUnavailable):
    def __init__(self):
        super().__init__('BACKUP_PROGRESS_INVALID')


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                      allow_nan=False, default=lambda v: sorted(v) if isinstance(v, set) else v).encode()


def _bounded(value):
    pending, count, estimated = [value], 0, 0
    while pending:
        current = pending.pop()
        count += 1
        estimated += 6 * len(current) + 3 if isinstance(current, str) else 24
        if count > MAX_PROGRESS_ITEMS:
            raise ProgressUnavailable('BACKUP_PROGRESS_LIMIT')
        if isinstance(current, dict):
            pending.extend(current.keys())
            pending.extend(current.values())
        elif isinstance(current, (list, tuple, set)):
            pending.extend(current)
    return estimated


def _progress_shape(value):
    """Reject malformed derived units before they can look like archive damage."""
    def checksum(item):
        return isinstance(item, str) and re.fullmatch('[0-9a-f]{64}', item) is not None

    def stamp(item):
        return (isinstance(item, list) and len(item) == 5
                and all(type(part) is int for part in item))

    def info(item):
        return (isinstance(item, dict) and isinstance(item.get('path'), str)
                and checksum(item.get('sha256')) and stamp(item.get('file_identity')))

    def strings(items):
        return isinstance(items, list) and all(isinstance(item, str) for item in items)

    byte_checks = value.get('seal_byte_checks', {})
    if (not isinstance(byte_checks, dict) or len(byte_checks) > MAX_PROGRESS_UNITS
            or any(not isinstance(path, str) or not isinstance(check, list)
                   or len(check) != 2 or not checksum(check[0]) or not stamp(check[1])
                   for path, check in byte_checks.items())):
        raise ValueError('备份字节复核检查点无效')

    for key, result in value['results'].items():
        valid = False
        if key == 'core:database':
            valid = info(result)
        elif key == 'core:database_structure':
            valid = type(result) is int
        elif isinstance(key, str) and key.startswith('core:configuration:'):
            valid = (checksum(key.removeprefix('core:configuration:'))
                     and isinstance(result, dict) and info(result.get('info'))
                     and isinstance(result.get('parsed'), dict))
        elif isinstance(key, str) and key.startswith('member:'):
            parts = key.split(':')
            valid = (len(parts) == 3 and parts[1].isdigit() and checksum(parts[2])
                     and isinstance(result, dict) and isinstance(result.get('path'), str)
                     and checksum(result.get('physical_sha256'))
                     and stamp(result.get('file_identity'))
                     and type(result.get('legacy_compressed')) is bool
                     and isinstance(result.get('storage_dependencies'), list)
                     and all(info(item) for item in result['storage_dependencies'])
                     and ((result.get('object_ref') is None and not result['legacy_compressed'])
                          or (result['legacy_compressed']
                              and evidence_objects.is_reference(result.get('object_ref')))))
        elif isinstance(key, str) and key.startswith('export:'):
            valid = (checksum(key[7:]) and isinstance(result, dict) and result.get('state') == 'READY'
                     and strings(result.get('snapshot_ids')) and strings(result.get('observation_ids'))
                     and isinstance(result.get('files'), list) and all(isinstance(f, dict)
                     and isinstance(f.get('path'), str) and checksum(f.get('sha256')) for f in result['files']))
        elif isinstance(key, str) and key.startswith('copy:'):
            valid = (checksum(key[5:]) and isinstance(result, dict)
                     and result.get('mode') in {'HARDLINK', 'COPY'} and info(result))
        elif isinstance(key, str) and key.startswith(('strategy:', 'format:', 'original:', 'binding:')):
            valid = checksum(key.partition(':')[2]) and (result is True or
                isinstance(result, dict) and set(result) == {'paths'} and strings(result['paths'])
                and all(path in value['guards'] for path in result['paths']))
        if not valid:
            raise InvalidProgress
    if not all(isinstance(path, str) and stamp(guard) for path, guard in value['guards'].items()):
        raise InvalidProgress
    state = value['closure']
    if state is None:
        return
    fields = {'table_index', 'rowid', 'rows', 'paths', 'documents', 'objects',
              'visited_documents', 'visited_objects', 'files', 'snapshots', 'observations', 'edges'}
    if not isinstance(state, dict) or set(state) != fields:
        raise InvalidProgress
    if (type(state['table_index']) is not int or state['table_index'] < 0
            or not (state['rowid'] is None or type(state['rowid']) is int)
            or not all(strings(state[key]) for key in
                       ('paths', 'visited_documents', 'snapshots', 'observations'))
            or not all(isinstance(state[key], dict) for key in
                       ('documents', 'objects', 'visited_objects', 'files', 'edges'))
            or not isinstance(state['rows'], list)
            or not all(isinstance(row, list) and len(row) == 3 and isinstance(row[0], str)
                       and type(row[1]) is int and checksum(row[2]) for row in state['rows'])):
        raise InvalidProgress
    if (not all(isinstance(path, str) and strings(hashes) and all(checksum(h) for h in hashes)
                for path, hashes in state['documents'].items())
            or not all(isinstance(path, str) and isinstance(item, dict)
                       and type(item.get('expand')) is bool
                       and evidence_objects.is_reference(item.get('reference'))
                       for path, item in state['objects'].items())
            or not all(path in state['objects'] and type(expand) is bool
                       for path, expand in state['visited_objects'].items())
            or not all(info(item) and item['path'] == path for path, item in state['files'].items())
            or not all(isinstance(path, str) and strings(children)
                       for path, children in state['edges'].items())
            or set(state['edges']) != set(state['visited_documents'])
            or not set(state['visited_documents']) <= set(state['paths'])
            or not set(state['visited_documents']) <= set(state['files'])):
        raise InvalidProgress


def _progress_path(root, backup_id):
    key = digest({'root': str(Path(root).resolve()), 'backup_id': backup_id})
    return owned_regular(root, 'data/state/verification/backup-progress/' + key + '.json')


def _stat_guard(value):
    return (value.st_dev, value.st_ino, value.st_mode, value.st_size,
            value.st_mtime_ns, value.st_ctime_ns, value.st_nlink)


def _read_progress(root, backup_id):
    """Bound allocation and never block on a substituted special cache file."""
    try:
        path = _progress_path(root, backup_id)
        try:
            before = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(before.st_mode):
            raise ProgressUnavailable('BACKUP_PROGRESS_UNAVAILABLE')
        if before.st_size > MAX_PROGRESS_BYTES:
            raise ProgressUnavailable('BACKUP_PROGRESS_LIMIT')
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or _stat_guard(opened) != _stat_guard(before):
                raise ProgressUnavailable('BACKUP_PROGRESS_UNAVAILABLE')
            raw = stream.read(before.st_size + 1)
            after = os.fstat(stream.fileno())
        current = _progress_path(root, backup_id).lstat()
        if (len(raw) != before.st_size or _stat_guard(before) != _stat_guard(after)
                or _stat_guard(after) != _stat_guard(current)):
            raise ProgressUnavailable('BACKUP_PROGRESS_UNAVAILABLE')
        return raw
    except (OSError, ValueError):
        raise ProgressUnavailable('BACKUP_PROGRESS_UNAVAILABLE') from None


def _absent_archive(root, backup_id):
    path = owned_regular(root, 'data/backups/ledger/' + backup_id)
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def _cleanup_progress(root, deadline):
    """Best-effort bounded removal of known progress for absent archives only.

    The caller owns the progress lock and has just confirmed a durable READY
    proof. Existing manual/archive progress and every ambiguous entry survive.
    This is not a global size cap or permission to sweep other derived state.
    """
    result = {'examined': 0, 'read_bytes': 0, 'deleted': 0, 'held': 0,
              'errors': 0, 'budget_exhausted': False, 'limit_reached': False}
    root = Path(root).resolve()
    try:
        folder = owned_regular(root, 'data/state/verification/backup-progress')
        if monotonic() >= deadline:
            result['budget_exhausted'] = True
            return result
        if not folder.exists():
            return result
        with os.scandir(folder) as entries:
            for entry in entries:
                if result['examined'] >= MAX_PROGRESS_CLEANUP_FILES:
                    result['limit_reached'] = True
                    break
                if monotonic() >= deadline:
                    result['budget_exhausted'] = True
                    break
                result['examined'] += 1
                try:
                    if re.fullmatch(r'[0-9a-f]{64}\.parts', entry.name) and entry.is_dir(follow_symlinks=False):
                        # Retired content is unreachable under this cursor's directory lock.
                        # Only well-named pages matching their own checksum can be reclaimed.
                        owner=folder/(entry.name[:-6]+'.json')
                        remaining = MAX_PROGRESS_CLEANUP_BYTES - result['read_bytes']
                        result['retired_pages_removed'] = result.get('retired_pages_removed', 0) + (
                            backup_progress_segments.cleanup_retired(owner, limit=1, meter=result,
                                                                    byte_budget=remaining))
                        continue
                    if not re.fullmatch('[0-9a-f]{64}\\.json', entry.name):
                        raise ValueError('unknown progress name')
                    relative = 'data/state/verification/backup-progress/' + entry.name
                    path = owned_regular(root, relative)
                    before = regular_identity(path)
                    size = before['stamp'][2]
                    if size > MAX_PROGRESS_BYTES:
                        raise ValueError('oversized progress')
                    if result['read_bytes'] + size > MAX_PROGRESS_CLEANUP_BYTES:
                        result['limit_reached'] = True
                        break
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    with os.fdopen(fd, 'rb') as stream:
                        raw = stream.read(size + 1)
                    result['read_bytes'] += len(raw)
                    if len(raw) != size or regular_identity(owned_regular(root, relative)) != before:
                        raise ValueError('progress changed during read')
                    envelope = json.loads(raw)
                    page_bytes = envelope.get('manifest', {}).get('page_bytes', 0)
                    remaining = MAX_PROGRESS_CLEANUP_BYTES - result['read_bytes']
                    if type(page_bytes) is not int or not 0 <= page_bytes <= remaining:
                        result['limit_reached'] = True
                        break
                    saved = _checkpoint_data(path, raw, byte_budget=remaining, read_tally=result)
                    _bounded(saved)
                    if (set(saved) - {'unit_cost_ms', 'strategy_positions', 'seal_byte_checks', 'rejected_proof'} != {'schema', 'binding', 'results', 'guards', 'closure', 'completed_units'}
                            or saved['schema'] != PROGRESS_SCHEMA
                            or not isinstance(saved['results'], dict)
                            or not isinstance(saved['guards'], dict)
                            or type(saved['completed_units']) is not int
                            or not 0 <= saved['completed_units'] <= MAX_PROGRESS_UNITS
                            or len(saved['results']) > MAX_PROGRESS_UNITS):
                        raise ValueError('unknown progress format')
                    binding = saved['binding']
                    backup_id = binding['backup_id']
                    if (set(binding) != {'root', 'backup_id', 'manifest_sha256', 'manifest_digest',
                                        'manifest_identity', 'validator'}
                            or binding['root'] != str(root)
                            or not isinstance(backup_id, str) or not backup_id or backup_id in {'.', '..'}
                            or Path(backup_id).name != backup_id
                            or not all(isinstance(binding[key], str)
                                       and re.fullmatch('[0-9a-f]{64}', binding[key])
                                       for key in ('manifest_sha256', 'manifest_digest', 'validator'))
                            or not isinstance(binding['manifest_identity'], list)
                            or len(binding['manifest_identity']) != 5
                            or not all(type(part) is int for part in binding['manifest_identity'])
                            or _progress_path(root, backup_id) != path):
                        raise ValueError('unknown progress binding')
                    _progress_shape(saved)
                    if not _absent_archive(root, backup_id):
                        result['held'] += 1
                        continue
                    if monotonic() >= deadline:
                        result['budget_exhausted'] = True
                        break
                    if (regular_identity(owned_regular(root, relative)) != before
                            or not _absent_archive(root, backup_id)):
                        result['held'] += 1
                        continue
                    if 'manifest' in envelope:
                        cursor_stamp = _stat_guard(path.lstat())
                        backup_progress_segments.retire(path, lambda: _expect_cursor(path, cursor_stamp),
                                                        collect_pages=False)
                    else:
                        path.unlink()
                    result['deleted'] += 1
                except (OSError, ValueError, KeyError, TypeError, RecursionError, ProgressUnavailable):
                    result['held'] += 1
                    result['errors'] += 1
    except (OSError, ValueError):
        result['errors'] += 1
    return result


@contextmanager
def _progress_lock(root):
    fd = None
    try:
        path = owned_regular(root, 'data/state/verification/backup-progress.lock')
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            before = path.lstat()
        except FileNotFoundError:
            before = None
        if before is not None and not stat.S_ISREG(before.st_mode):
            raise ValueError('进度锁必须是普通文件')
        path = owned_regular(root, 'data/state/verification/backup-progress.lock')
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        opened = os.fstat(fd)
        if (not stat.S_ISREG(opened.st_mode)
                or (before is not None and _stat_guard(opened) != _stat_guard(before))
                or _stat_guard(opened) != _stat_guard(path.lstat())):
            raise ValueError('进度锁身份已变化')
    except (OSError, ValueError):
        if fd is not None:
            os.close(fd)
        raise ProgressUnavailable('BACKUP_PROGRESS_UNAVAILABLE') from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ProgressUnavailable('BACKUP_VERIFICATION_BUSY') from None
        except OSError:
            raise ProgressUnavailable('BACKUP_PROGRESS_UNAVAILABLE') from None
        try:
            path = owned_regular(root, 'data/state/verification/backup-progress.lock')
            if _stat_guard(os.fstat(fd)) != _stat_guard(path.lstat()):
                raise ValueError('进度锁身份已变化')
        except (OSError, ValueError):
            raise ProgressUnavailable('BACKUP_PROGRESS_UNAVAILABLE') from None
        yield
    finally:
        os.close(fd)


def _checkpoint_data(path, raw, *, byte_budget=None, read_tally=None):
    envelope = json.loads(raw)
    if 'manifest' in envelope:
        try:
            return backup_progress_segments.load(path, envelope, byte_budget, read_tally=read_tally)
        except (FileNotFoundError, ValueError, KeyError, TypeError, RecursionError) as exc:
            raise InvalidProgress() from exc
        except OSError as exc:
            raise ProgressUnavailable('BACKUP_PROGRESS_UNAVAILABLE') from exc
    saved = envelope['progress']
    if set(envelope) != {'progress', 'sha256'} or envelope['sha256'] != hashlib.sha256(_encoded(saved)).hexdigest():
        raise ValueError('checkpoint checksum')
    return saved


def _write_checkpoint(path, data, before_replace):
    estimated = _bounded(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = _stat_guard(path.lstat()) if path.exists() else None
    folder = backup_progress_segments.directory(path)
    if estimated < MAX_PROGRESS_BYTES and not folder.exists():
        return _publish_checkpoint(path, data, before_replace, stamp, estimated)
    folder.mkdir(exist_ok=True)
    with backup_progress_segments.locked(folder, exclusive=True):
        if (_stat_guard(path.lstat()) if path.exists() else None) != stamp:
            raise ProgressUnavailable('BACKUP_PROGRESS_CHANGED')
        # Marker belongs to this writer; an exclusive directory lock supplies
        # liveness. An interrupted build is retained until a new owner recovers.
        backup_proofs._write(folder/'writing',json.dumps({'owner':path.stem,'pid':os.getpid()}).encode())
        (folder/'retired').unlink(missing_ok=True)
        result=_publish_checkpoint(path, data, before_replace, stamp, estimated, parts=folder)
        (folder/'writing').unlink(missing_ok=True)
        return result


def _publish_checkpoint(path, data, before_replace, stamp, estimated, parts=None):
    previous = None
    keep, writes = {}, {}
    parent_sha = None
    if parts is not None and stamp is not None:
        prior = backup_proofs._read(path, MAX_PROGRESS_BYTES)
        parent_sha = hashlib.sha256(prior).hexdigest()
        if len(prior) <= backup_proofs.MAX_ROOT_BYTES:
            try:
                envelope=json.loads(prior)
            except ValueError:
                envelope={}
            if isinstance(envelope,dict) and envelope.get('manifest', {}).get('format') == backup_progress_segments.FORMAT:
                previous = envelope
    if estimated < MAX_PROGRESS_BYTES:
        body = _encoded(data)
        raw = b'{"sha256":' + json.dumps(hashlib.sha256(body).hexdigest()).encode() + b',"progress":' + body + b'}\n'
    else:
        raw = backup_progress_segments.save(path, data, parent_sha, keep, writes=writes)
    if len(raw)>MAX_PROGRESS_BYTES:
        raise ProgressUnavailable('BACKUP_PROGRESS_LIMIT')
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix='.backup-progress-', dir=path.parent)
    except (OSError, ValueError):
        raise ProgressUnavailable('BACKUP_PROGRESS_UNAVAILABLE') from None
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        before_replace()
        if (_stat_guard(path.lstat()) if path.exists() else None) != stamp:
            raise ProgressUnavailable('BACKUP_PROGRESS_CHANGED')
        if previous is not None:
            backup_proofs._write(parts/'previous.json', prior)
        os.replace(temporary, path)
        backup_progress_segments.sync_folder(path.parent)
        if parts is not None:
            try:
                backup_progress_segments.sweep(path, set(keep), previous)
            except (OSError, ValueError, KeyError, TypeError, RecursionError):
                pass  # Failure to collect disposable pages cannot undo a durable cursor.
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return {'checkpoint_bytes': len(raw) + sum(keep.values()), 'checkpoint_root_bytes': len(raw),
            'checkpoint_parts': len(keep), 'checkpoint_written_parts': len(writes),
            'checkpoint_written_bytes': len(raw) + sum(writes.values()) + (len(prior) if previous else 0),
            'checkpoint_digest': hashlib.sha256(raw).hexdigest()}


def _expect_cursor(path, expected):
    if (_stat_guard(path.lstat()) if path.exists() else None) != expected:
        raise ValueError('cursor changed before retirement')


def _retire_invalid_cursor(root, backup_id, error):
    if not hasattr(error, 'cursor_stamp'):
        return
    stamp = error.cursor_stamp
    try:
        cursor = _progress_path(root, backup_id)
        backup_progress_segments.retire(cursor, lambda: _expect_cursor(cursor, stamp))
    except (OSError, ValueError):
        pass  # A changed cursor belongs to its newer writer.


# Only the creation writer, before opening a hash-checked immutable capture,
# may share row digests between slices. The independent restore verifier and
# new processes always start cold. Never derive an entry from a saved cursor.
_CAPTURE_ROW_HASHES = {}
_CAPTURE_ROW_LIMIT = 16384


def _capture_guard(path):
    if any(os.path.lexists(str(path) + suffix) for suffix in ('-wal', '-journal')):
        return None
    return tuple(file_identity(path))


class Progress:
    def __init__(self, root, backup_id, deadline, binding, started=None, wall_started=None):
        self.root, self.backup_id, self.deadline = Path(root).resolve(), backup_id, deadline
        try:
            self.path = _progress_path(root, backup_id)
        except (OSError, ValueError):
            raise ProgressUnavailable('BACKUP_PROGRESS_UNAVAILABLE') from None
        self.phase = 'core'
        self.started = monotonic() if started is None else started
        self.wall_started = wall_time() if wall_started is None else wall_started
        self.last_unit_cost = {}
        self.unit_times = {}
        self.original_hits = self.position_hits = self.rebound = 0
        self.changed_dependencies = {}
        self.units_this_call = 0
        self.reused = 0
        self.invalidated_units = 0
        self.capture_rows = None
        self.prefix_rows_reused = self.prefix_rows_hashed = self.prefix_bytes_hashed = 0
        self.resumed = False
        self.invalidation = None
        self.data = {'schema': PROGRESS_SCHEMA, 'binding': binding, 'results': {},
                     'guards': {}, 'closure': None, 'completed_units': 0}
        self.checkpoint_seconds = 0.0
        self.checkpoint_stats = {}
        self.admission = {}
        self.expected_hashes = {}
        empty = self.data
        self.loaded_stamp = _stat_guard(self.path.lstat()) if self.path.exists() else None
        raw = _read_progress(root, backup_id)
        if (_stat_guard(self.path.lstat()) if self.path.exists() else None) != self.loaded_stamp:
            raise ProgressUnavailable('BACKUP_PROGRESS_CHANGED')
        try:
            if raw is not None:
                saved = _checkpoint_data(self.path, raw)
                _bounded(saved)
                if (saved['schema'] != PROGRESS_SCHEMA
                        or not isinstance(saved['results'], dict)
                        or not isinstance(saved['guards'], dict)
                        or type(saved['completed_units']) is not int
                        or not 0 <= saved['completed_units'] <= MAX_PROGRESS_UNITS
                        or len(saved['results']) > MAX_PROGRESS_UNITS):
                    raise ValueError('progress binding')
                _progress_shape(saved)
                self.data, self.invalidation = retained_progress(saved, binding)
                self.invalidated_units = max(0, saved['completed_units'] - self.data['completed_units'])
                self.resumed = True
                if not self.invalidation:
                    stored = self.data.get('unit_cost_ms', {})
                    if isinstance(stored, dict):
                        for kind, cost in stored.items():
                            if isinstance(kind, str) and type(cost) is int and 0<cost<=86_400_000:
                                self.last_unit_cost[kind]=cost/1000
                self.invalidate_changed()
        except ProgressUnavailable as exc:
            if isinstance(exc, InvalidProgress):
                exc.cursor_stamp = self.loaded_stamp
                raise
            if str(exc) == 'BACKUP_PROGRESS_UNAVAILABLE':
                raise
            self.data, self.resumed = empty, False
            self.invalidated_units = None  # An unreadable cursor has no trustworthy prior count.
            self.invalidation = 'PROGRESS_OR_DEPENDENCY_CHANGED'
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            self.data, self.resumed = empty, False
            self.invalidated_units = None  # An unreadable cursor has no trustworthy prior count.
            self.invalidation = 'PROGRESS_OR_DEPENDENCY_CHANGED'

    def bind_capture_rows(self, path):
        guard = _capture_guard(path)
        if guard is None:
            return
        binding = self.data['binding']
        key = (str(path), guard, binding['capture'], digest(binding['rules']))
        if key not in _CAPTURE_ROW_HASHES:
            _CAPTURE_ROW_HASHES.clear()  # One bounded physical capture per process.
            _CAPTURE_ROW_HASHES[key] = {}
        self.capture_rows = (path, guard, _CAPTURE_ROW_HASHES[key])

    def row_cache(self, db):
        if self.capture_rows:
            path, guard, values = self.capture_rows
            if (db.execute('PRAGMA database_list').fetchone()[2] == str(path)
                    and _capture_guard(path) == guard):
                return values
        return None

    def invalidate_changed(self, *, semantic_retry=False, dependency_id=None):
        guards = self.data['guards']
        changed = {path for path, stamp in guards.items()
                   if file_identity(owned_regular(self.root, path)) != stamp}
        # A link operation changes ctime even for unchanged physical bytes.
        # Only rebind sealed semantic dependencies with a previous byte witness.
        if changed and not semantic_retry and 'backup_id' in self.data['binding']:
            from china_stock_sim.ledger.maintenance import _verified_backup_file
            checks = self.data.get('seal_byte_checks', {})
            prefix = 'data/backups/ledger/' + self.data['binding']['backup_id'] + '/evidence/'
            # Cold member results carry their own physical stamps. Rebuild
            # those units through the normal selective invalidation path.
            member_paths = set()
            for name, member in self.data['results'].items():
                if name.startswith('member:'):
                    member_paths.update(prefix + item['path'] for item in
                                        [member, *member['storage_dependencies']])
            for path in sorted(changed - member_paths):
                if self.started + self.elapsed() >= self.deadline:
                    break
                witness = checks.get(path)
                if not path.startswith(prefix) or not witness or witness[1] != guards[path]:
                    continue
                info = _verified_backup_file(self.root, path)
                if info['sha256'] == witness[0]:
                    guards[path] = witness[1] = info['file_identity']
                    changed.remove(path)
                    self.rebound += 1
        if dependency_id:
            changed.update(path for path in guards if hashlib.sha256(path.encode()).hexdigest() == dependency_id)
        if not changed and not semantic_retry:
            return
        samples = []
        for path in sorted(changed)[:3]:
            sample = {'id': hashlib.sha256(path.encode()).hexdigest()}
            if re.fullmatch(r'data/(?:plans/[a-z0-9_-]+|normalized/evidence-objects/[0-9a-f]{2})/[0-9a-f]{64}\.json(?:\.zlib)?', path):
                sample['path'] = path
            samples.append(sample)
        self.changed_dependencies = {'changed_dependency_count': len(changed), 'dependency_samples': samples}
        binding = self.data['binding']
        archive = binding.get('backup_id') or binding['archive']
        folder = 'data/backups/ledger/' + archive + '/'
        prefix = folder + 'evidence/'
        # Old strategy booleans and closure cursors cannot identify individual inputs.
        # Retain only independently guarded members. Rebuild semantics from originals.
        results = {}
        kept = {}
        for key, value in self.data['results'].items():
            if key.startswith('format:') and folder + 'ledger.sqlite3' not in changed:
                results[key] = value  # Index format only reads the bound capture database.
            elif key.startswith(('original:', 'binding:')) and isinstance(value, dict):
                paths = value['paths']
                if folder + 'ledger.sqlite3' not in changed and not changed.intersection(paths):
                    results[key] = value
                    kept.update((path, guards[path]) for path in paths)
            elif key.startswith(('member:', 'copy:')):
                items = [value, *value.get('storage_dependencies', [])]
                paths = [prefix + item['path'] for item in items]
                if all(path not in changed and guards.get(path) == item['file_identity']
                       for path, item in zip(paths, items)):
                    results[key] = value
                    kept.update((path, guards[path]) for path in paths)
            elif key == 'core:database' or key.startswith('core:configuration:'):
                info = value if key == 'core:database' else value['info']
                path = folder + info['path']
                if path not in changed and guards.get(path) == info['file_identity']:
                    results[key] = value
                    kept[path] = guards[path]
        if 'core:database' in results and 'core:database_structure' in self.data['results']:
            # This unit reads only the guarded database and the bound manifest.
            results['core:database_structure'] = self.data['results']['core:database_structure']
        if self.invalidated_units is not None:
            self.invalidated_units += max(0, self.data['completed_units'] - len(results))
        self.data.update(results=results, guards=kept, completed_units=len(results), closure=None)
        self.invalidation = 'BACKUP_DEPENDENCIES_RECHECKING'

    def wait_for_stable_evidence(self, error):
        self.invalidate_changed(semantic_retry=True, dependency_id=error.details.get('dependency_id'))
        self.save()
        return {'state': 'WAITING', 'backup_id': self.data['binding'].get('backup_id', self.backup_id),
                'reason': 'BACKUP_EVIDENCE_CHANGED', 'verification_phase': self.phase,
                'verification_progress': {**self.summary(), **error.details}}

    def _check_guards(self, guards=None):
        for relative, guard in (self.data['guards'] if guards is None else guards).items():
            if file_identity(owned_regular(self.root, relative)) != guard:
                expected = self.expected_hashes.get(relative)
                if expected:
                    from china_stock_sim.ledger.maintenance import _verified_backup_file
                    _verified_backup_file(self.root, relative, expected)
                raise EvidenceChanged(relative)

    def guard(self, folder, info):
        relative = str((folder / info['path']).relative_to(self.root))
        guard = info['file_identity']
        self.expected_hashes[relative] = info['sha256']
        if file_identity(owned_regular(self.root, relative)) != guard:
            raise EvidenceChanged(relative)
        prior = self.data['guards'].get(relative)
        if prior is not None and prior != guard:
            raise EvidenceChanged(relative)
        self.data['guards'][relative] = guard

    def before(self, phase=None):
        if phase is not None:
            self.phase = phase
        # A positive call admits one bounded work unit, including the mandatory
        # header/guard replay that precedes it. Otherwise a tiny slice could
        # repeatedly expire in replay and never reach its first unfinished unit.
        window = _FIRST_UNIT_WINDOW.get()
        if window is not None and self.started + self.elapsed() >= window[1]:
            raise Paused
        if self.units_this_call > 0 and self.elapsed() >= self.deadline - self.started:
            raise Paused

    def completed(self):
        self.units_this_call += 1
        self.data['completed_units'] += 1
        if self.data['completed_units'] > MAX_PROGRESS_UNITS:
            raise ProgressUnavailable('BACKUP_PROGRESS_LIMIT')

    def unit(self, key, function):
        kind = key.partition(':')[0]
        if 'archive' in self.data['binding'] and kind in {'original', 'binding', 'export', 'copy'}:
            self.phase = kind
        self.before()
        if key.startswith(('format:', 'original:', 'binding:')) and key not in self.data['results']:
            legacy = 'strategy:' + key.partition(':')[2]
            if legacy in self.data['results']:
                self.data['results'][key] = self.data['results'].pop(legacy)
        if key in self.data['results']:
            self.reused += 1
            return True if kind in {'format', 'original', 'binding'} else self.data['results'][key]
        # Admit the first unit even on a very short slice. After a comparable
        # unit has completed, use its measured cost before starting another.
        group = self.phase + ':' + kind
        estimate = self.last_unit_cost.get(group)
        if estimate is not None and self.elapsed() + estimate >= self.deadline - self.started:
            window = _FIRST_UNIT_WINDOW.get()
            needed = self.elapsed() + estimate
            self.admission = {'required_unit_ms': math.ceil(estimate * 1000)}
            if (self.units_this_call or window is None or needed < window[0]
                    or self.started + needed >= window[1]):
                raise Paused
            self.admission['extended_first_unit'] = True
        began = monotonic()
        if kind in {'original', 'binding'}:
            sealed = self.data['binding'].get('backup_id')
            base = self.root / 'data/backups/ledger' / sealed / 'evidence' if sealed else self.root
            with archive_unit_files(base) as files:
                result = function()
            if sealed:
                files = {str((base / path).relative_to(self.root)): stamp for path, stamp in files.items()}
            for path, stamp in files.items():
                if self.data['guards'].setdefault(path, stamp) != stamp:
                    raise EvidenceChanged(path)
            saved = {'paths': sorted(files)} if result is True else result
        else:
            saved = result = function()
        elapsed = monotonic() - began
        self.last_unit_cost[group] = elapsed
        if elapsed > 0:
            self.data.setdefault('unit_cost_ms', {})[group] = math.ceil(elapsed*1000)
        self.unit_times[kind] = self.unit_times.get(kind, 0.0) + elapsed
        self.data['results'][key] = saved
        self.completed()
        return result

    def save(self):
        began = monotonic()
        def check_before_publish():
            if (_stat_guard(self.path.lstat()) if self.path.exists() else None) != self.loaded_stamp:
                raise ProgressUnavailable('BACKUP_PROGRESS_CHANGED')
            self._check_guards()
            if self.data['binding'].get('backup_id'):
                validator_sources.require_current()

        self.checkpoint_stats = _write_checkpoint(self.path, self.data, check_before_publish) or {}
        self.loaded_stamp = _stat_guard(self.path.lstat())
        self.checkpoint_seconds = round(monotonic() - began, 6)

    def clear(self):
        try:
            backup_progress_segments.retire(self.path, lambda: _expect_cursor(self.path, self.loaded_stamp))
            return True
        except (OSError, ValueError):
            pass  # A completed verification does not depend on cache cleanup.
        return False

    def elapsed(self):
        # A host can suspend its monotonic clock. An elapsed calendar slice
        # must still yield after the current unit on wake. Backward wall-clock
        # adjustments cannot extend the monotonic limit.
        return max(monotonic() - self.started, wall_time() - self.wall_started)

    def summary(self):
        return {'original_proof_hits': self.original_hits, 'strategy_rows_skipped': self.position_hits,
                'dependencies_rebound': self.rebound, **self.changed_dependencies, **self.checkpoint_stats, **self.admission, 'resumed': self.resumed,
                'units_completed': self.data['completed_units'],
                'units_this_call': self.units_this_call, 'units_reused': self.reused,
                'units_invalidated': self.invalidated_units,
                'operation': 'capture_seal' if 'archive' in self.data['binding'] else 'independent_verify',
                'prefix_rows_reused': self.prefix_rows_reused, 'prefix_rows_hashed': self.prefix_rows_hashed,
                'prefix_bytes_hashed': self.prefix_bytes_hashed,
                'checkpoint_ms': round(1000 * self.checkpoint_seconds),
                'unit_active_ms': {k: round(1000 * seconds) for k, seconds in self.unit_times.items()},
                'invalidation': self.invalidation,
                'slice_elapsed_ms': round(1000 * self.elapsed()),
                'slice_overrun_ms': round(1000 * max(0, self.started + self.elapsed() - self.deadline))}


def _phase(progress, name, function):
    """At most one observed span per phase per invocation, including normal yields."""
    if progress is None:
        return function()
    progress.phase = name
    result = {}

    def call():
        try:
            progress.before()
            result['value'] = function()
            return {'state': 'COMPLETE'}
        except Paused:
            result['paused'] = True
            return {'state': 'WAITING', 'reason': 'BACKUP_VERIFICATION_BUDGET_EXHAUSTED'}
        except ProgressUnavailable as exc:
            result['unavailable'] = exc
            return {'state': 'WAITING', 'reason': str(exc)}

    stage('backup.verify.' + name, call)
    if result.get('paused'):
        raise Paused
    if 'unavailable' in result:
        raise result['unavailable']
    return result['value']


def _new_closure():
    return {'table_index': 0, 'rowid': None, 'rows': [], 'paths': set(), 'documents': {},
            'objects': {}, 'visited_documents': set(), 'visited_objects': {}, 'files': {},
            'snapshots': set(), 'observations': set(), 'edges': {}}


def _restore_closure(value):
    for key in ('paths', 'visited_documents', 'snapshots', 'observations'):
        value[key] = set(value[key])
    value['documents'] = {k: set(v) for k, v in value['documents'].items()}
    return value


def _projection(body, *, business_only=False):
    from china_stock_sim.ledger.maintenance import _references

    paths, snapshots, observations, documents, objects = set(), set(), set(), {}, {}
    if not business_only:
        _references(body, paths, snapshots, observations, documents, objects)
    children, found_snapshots, found_observations = business_references(body)
    for path, hashes in children.items():
        documents.setdefault(path, set()).update(hashes)
        paths.add(path)
    snapshots.update(found_snapshots)
    observations.update(found_observations)
    return paths, snapshots, observations, documents, objects, children


def _document_projection(root, relative, expected, layout, business_only, reuse):
    key = digest([relative, expected, business_only])
    kind = 'backup_document_references'
    saved = validation_details(root, kind, key) if reuse else None
    if saved:
        paths, snapshots, observations, documents, objects, children = saved['projection']
        return saved['info'], (set(paths), set(snapshots), set(observations),
                               {p: set(h) for p, h in documents.items()}, objects,
                               {p: set(h) for p, h in children.items()})
    body, info = read_business_document(root, {'path': relative, 'content_hash': expected})
    projected = _projection(body, business_only=business_only)
    if reuse:
        paths, snapshots, observations, documents, objects, children = projected
        wire = [sorted(paths), sorted(snapshots), sorted(observations),
                {p: sorted(h) for p, h in documents.items()}, objects, {p: sorted(h) for p, h in children.items()}]
        remember_validation(root, kind, key, [{**info, 'file_identity': layout['file_identity']},
                            *layout['storage_dependencies']], details={'info': info, 'projection': wire})
    return info, projected


def _merge_projection(state, projection):
    paths, snapshots, observations, documents, objects, _ = projection
    state['paths'].update(paths)
    state['snapshots'].update(snapshots)
    state['observations'].update(observations)
    for path, hashes in documents.items():
        state['documents'].setdefault(path, set()).update(hashes)
        if len(state['documents'][path]) != 1:
            raise ValueError('备份递归业务原件存在冲突摘要')
    for path, item in objects.items():
        previous = state['objects'].get(path)
        if previous and previous['reference'] != item['reference']:
            raise ValueError('同一CAS对象存在冲突引用')
        state['objects'][path] = {**item, 'expand': item['expand'] or bool(previous and previous['expand'])}
    if len(state['paths']) + len(state['objects']) > 100_000:
        raise ValueError('备份引用闭包超出范围')


def _add_file(state, item, root, progress):
    previous = state['files'].get(item['path'])
    if previous and previous['sha256'] != item['sha256']:
        raise ValueError('备份证据存在冲突摘要')
    state['files'][item['path']] = item
    if progress is not None:
        progress.guard(root, item)


def _check_graph(state):
    active, depths = set(), {}

    def visit(path):
        if path in active or len(active) >= 64:
            raise ValueError('业务证据引用形成循环或超出深度范围')
        if path in depths:
            return depths[path]
        active.add(path)
        depth = 1 + max((visit(child) for child in state['edges'].get(path, [])), default=0)
        active.remove(path)
        if depth > 64:
            raise ValueError('业务证据依赖超出有界核验范围')
        depths[path] = depth
        return depth

    for path in state['visited_documents']:
        visit(path)


def ledger_closure(root, db, *, progress=None, references=None, business_only=False):
    """Scan one row/document/object, retain only references and verified file metadata."""
    root = Path(root)
    state = (progress.data.get('closure') if progress is not None else None)
    if state is None:
        state = _new_closure()
        if progress is not None:
            progress.data['closure'] = state
    else:
        try:
            state = _restore_closure(state)
        except (KeyError, TypeError, ValueError):
            raise InvalidProgress from None
    if references:
        state['paths'].update(references)
        for path, hashes in references.items():
            state['documents'].setdefault(path, set()).update(hashes)
    tables = tables_for_version(db.execute('PRAGMA user_version').fetchone()[0]) if db else []
    if progress is not None and (type(state['table_index']) is not int
            or not 0 <= state['table_index'] <= len(tables)
            or not (state['rowid'] is None or type(state['rowid']) is int)
            or not isinstance(state['rows'], list)):
        raise InvalidProgress
    row_cache = progress.row_cache(db) if progress is not None and db is not None else None
    # A cursor alone is not completion evidence. Reconcile its exact row prefix
    # against the immutable, hash-checked database before accepting skipped work.
    if progress is not None:
        expected = []
        cached_tables = {table for table, _ in row_cache} if row_cache else set()
        for index, table in enumerate(tables):
            if index > state['table_index']:
                break
            compact = table in cached_tables
            columns = 'rowid' if compact else 'rowid,data'
            query = f'SELECT {columns} FROM {table}'
            args = ()
            if index == state['table_index']:
                if state['rowid'] is None:
                    break
                query += ' WHERE rowid<=?'
                args = (state['rowid'],)
            for row in db.execute(query + ' ORDER BY rowid', args):
                key = (table, row['rowid'])
                checksum = row_cache.get(key) if compact else None
                if checksum is None:
                    if compact:
                        data = db.execute(f'SELECT data FROM {table} WHERE rowid=?', (row['rowid'],)).fetchone()[0]
                    else:
                        data = row['data']
                    raw = data.encode()
                    checksum = hashlib.sha256(raw).hexdigest()
                    progress.prefix_rows_hashed += 1
                    progress.prefix_bytes_hashed += len(raw)
                    if row_cache is not None and len(row_cache) < _CAPTURE_ROW_LIMIT:
                        row_cache[key] = checksum
                else:
                    progress.prefix_rows_reused += 1
                expected.append([table, row['rowid'], checksum])
        if row_cache is not None and progress.row_cache(db) is not row_cache:
            raise EvidenceChanged('ledger.sqlite3')
        if expected != state['rows']:
            raise InvalidProgress
    for index in range(state['table_index'], len(tables)):
        table = tables[index]
        query, arguments = f'SELECT rowid,data FROM {table}', ()
        if state['rowid'] is not None:
            query += ' WHERE rowid>?'
            arguments = (state['rowid'],)
        for row in db.execute(query + ' ORDER BY rowid', arguments):
            if progress is not None:
                progress.before('closure')
            projection = _projection(json.loads(row['data']))
            _merge_projection(state, projection)
            checksum = hashlib.sha256(row['data'].encode()).hexdigest()
            if row_cache is not None and len(row_cache) < _CAPTURE_ROW_LIMIT:
                row_cache[table, row['rowid']] = checksum
            state['rows'].append([table, row['rowid'], checksum])
            state['rowid'] = row['rowid']
            if progress is not None:
                progress.completed()
        state['table_index'], state['rowid'] = index + 1, None
    pending = deque(sorted(state['paths'] - state['visited_documents']))
    objects = deque(sorted(path for path, item in state['objects'].items()
                           if state['visited_objects'].get(path) != item['expand']))
    queued_documents, queued_objects = set(pending), set(objects)
    while pending or objects:
        discovered = None
        if pending:
            relative = pending.popleft()
            queued_documents.remove(relative)
            if progress is not None:
                progress.before('closure')
            hashes = state['documents'].get(relative, {Path(relative).stem})
            if len(hashes) != 1:
                raise ValueError('同一业务原件存在冲突摘要')
            expected = next(iter(hashes))
            try:
                layout = document_layout(root, relative, expected)
            except (LedgerError, BlockingIOError, InterruptedError, TimeoutError):
                raise
            except (OSError, ValueError):
                # The streaming layout guard precedes the public reader; retain
                # that reader's exact logical-path diagnostic on this preflight.
                raise LedgerError('INTEGRITY_ERROR', '业务决策原件缺失、路径无效或内容损坏',
                                  path=relative) from None
            info, projection = _document_projection(root, relative, expected, layout, business_only,
                                                  reuse=progress is not None or business_only)
            discovered = projection
            if file_identity(owned_regular(root, relative)) != layout['file_identity']:
                raise EvidenceChanged(relative)
            _add_file(state, {**info, 'file_identity': layout['file_identity']}, root, progress)
            for dependency in layout['storage_dependencies']:
                if file_identity(owned_regular(root, dependency['path'])) != dependency['file_identity']:
                    raise EvidenceChanged(dependency['path'])
                _add_file(state, dependency, root, progress)
            _merge_projection(state, projection)
            state['edges'][relative] = sorted(projection[-1])
            state['visited_documents'].add(relative)
            if business_only and len(state['visited_documents']) > 4096:
                raise ValueError('业务证据依赖超出有界核验范围')
        else:
            relative = objects.popleft()
            queued_objects.remove(relative)
            if progress is not None:
                progress.before('closure')
            item = state['objects'][relative]
            reference, expand = item['reference'], item['expand']
            before = file_identity(owned_regular(root, relative))
            if expand:
                body = evidence_objects.read_json(root, reference)
                projection = _projection(body)
                discovered = projection
                del body
                _merge_projection(state, projection)
            elif not cached_validation(root, 'opaque_evidence_object', digest(reference)):
                evidence_objects.verify(root, reference)
            if file_identity(owned_regular(root, relative)) != before:
                raise EvidenceChanged(relative)
            info = {'path': relative, 'sha256': reference['_evidence_ref']['stored_sha256'],
                    'kind': 'evidence_object', 'file_identity': before}
            if not expand:
                remember_validation(root, 'opaque_evidence_object', digest(reference), [info])
            _add_file(state, info, root, progress)
            state['visited_objects'][relative] = expand
        if discovered is not None:
            for path in sorted(discovered[0]):
                if path not in state['visited_documents'] and path not in queued_documents:
                    pending.append(path)
                    queued_documents.add(path)
            for path in sorted(discovered[4]):
                if (state['visited_objects'].get(path) != state['objects'][path]['expand']
                        and path not in queued_objects):
                    objects.append(path)
                    queued_objects.add(path)
        if progress is not None:
            progress.completed()
    if progress is not None:
        progress.before('closure')
    _check_graph(state)
    if (state['paths'] != state['visited_documents']
            or any(state['visited_objects'].get(p) != v['expand'] for p, v in state['objects'].items())
            or any(len(hashes) != 1 or state['files'].get(path, {}).get('content_hash') not in hashes
                   for path, hashes in state['documents'].items())):
        raise ValueError('备份递归业务原件存在冲突摘要或未完成节点')
    return {'files': list(state['files'].values()), 'snapshots': state['snapshots'],
            'observations': state['observations']}


def document_files(root, references):
    return ledger_closure(root, None, references=references, business_only=True)

class IndexRows(Mapping):
    """Read one authoritative index at a time from an already fixed DB snapshot."""

    def __init__(self, db, table):
        self.db, self.table = db, table

    def __iter__(self):
        for row in self.db.execute(f'SELECT account_id,id FROM {self.table} ORDER BY rowid'):
            yield row['account_id'], row['id']

    def __len__(self):
        return self.db.execute(f'SELECT COUNT(*) FROM {self.table}').fetchone()[0]

    def __getitem__(self, key):
        row = self.db.execute(f'SELECT id,account_id,data FROM {self.table} '
                              'WHERE account_id=? AND id=?', key).fetchone()
        if row is None:
            raise KeyError(key)
        value = json.loads(row['data'])
        return {**value, 'id': row['id'], 'account_id': row['account_id']}


# Only successful semantic checks are shared. No source path, SQL relationship
# or backup-level success is portable. The progress writer lock serializes use.
_ORIGINALS = OrderedDict()


class ArchiveStrategy:
    def __init__(self, root, progress, archived, database, expected):
        self.root, self.progress, self.archived = root, progress, archived
        self.database, self.expected = database, expected
        self.rule = progress.data['binding']['validator']
        self.prefix = str(root.relative_to(progress.root)) + '/'

    def original(self, table, row, validate):
        key = (str(self.progress.root), self.rule, table, digest(row))
        proof = _ORIGINALS.get(key)
        if proof and all(self.archived.get(path, {}).get('sha256') == checksum
                         for path, checksum in proof):
            files = {path: self.archived[path]['file_identity'] for path, _ in proof}
            self.progress.original_hits += 1
        else:
            with archive_unit_files(self.root) as files:
                validate()
            if 0 < len(files) <= 512 and all(
                    self.archived.get(path, {}).get('file_identity') == stamp
                    for path, stamp in files.items()):
                _ORIGINALS[key] = tuple((path, self.archived[path]['sha256']) for path in files)
                if len(_ORIGINALS) > 256:
                    _ORIGINALS.popitem(last=False)
        # Bind the destination stamps to this unit and the final pre-publish guard.
        _unit_files(self.root, [{'path': path, 'file_identity': stamp} for path, stamp in files.items()])
        checks = self.progress.data.setdefault('seal_byte_checks', {})
        for path, stamp in files.items():
            info = self.archived.get(path)
            if info and info['file_identity'] == stamp and len(checks) < MAX_PROGRESS_UNITS:
                checks[self.prefix + path] = [info['sha256'], stamp]

    def walk(self, kind, rows, check):
        # Position is an optional hint. A changed DB, rule or missing unit
        # falls back to indexed traversal with individual checkpoint lookups.
        data = self.progress.data
        if not isinstance(data.get('strategy_positions'), dict):
            data['strategy_positions'] = {}
        positions = data['strategy_positions']
        group = kind + ':' + rows.table
        entry = positions.get(group)
        last, keys = None, []
        if isinstance(entry, list) and len(entry) == 3:
            end, tokens, checksum = entry
            if (type(end) is int and -(2**63) <= end < 2**63 and isinstance(tokens, list)
                    and 0 < len(tokens) <= 4096
                    and all(isinstance(k, str) and k.startswith(kind + ':') and k in data['results']
                            for k in tokens)
                    and checksum == digest([self.database, self.rule, group, end, tokens])
                    and len(set(tokens)) == len(tokens)
                    and rows.db.execute(f'SELECT COUNT(*) FROM {rows.table} WHERE rowid<=?', (end,)).fetchone()[0] == len(tokens)):
                last, keys = end, tokens.copy()
                self.progress.before()
                self.expected.update(keys)
                self.progress.reused += len(keys)
                self.progress.position_hits += len(keys)
        sql = f'SELECT rowid,account_id,id FROM {rows.table}'
        if last is not None:
            sql += ' WHERE rowid>?'
        try:
            for row in rows.db.execute(sql + ' ORDER BY rowid', () if last is None else (last,)):
                token = check((row['account_id'], row['id']))
                last = row[0]
                if len(keys) <= 4096:
                    keys.append(token)
                    if len(keys) > 4096:
                        positions.pop(group, None)
        finally:
            if keys and len(keys) <= 4096:
                positions[group] = [last, keys, digest([self.database, self.rule, group, last, keys])]


def strategy_integrity(root, db, *, unit=None, archive=None):
    """Same policy/decision/attempt checks, with no all-history index materialization."""
    from china_stock_sim.common.strategy_transitions import verify_transition_chain
    from china_stock_sim.ledger.account_policies import verified_policy
    from china_stock_sim.ledger.plan_storage import FORMAT as PLAN_FORMAT
    from china_stock_sim.ledger.plan_storage import resolve_plan, verified_header_cached
    from china_stock_sim.ledger.strategy_decisions import (
        resolve_decision_index,
        verify_decision_record,
    )

    if db.execute('PRAGMA user_version').fetchone()[0] < 3:
        return []
    issues = []
    accounts = dict(db.execute('SELECT account_id,strategy_id FROM accounts'))
    bases = dict(db.execute("""SELECT account_id,COUNT(*) FROM account_policies
        WHERE json_extract(data,'$.effective_session') IS NULL GROUP BY account_id"""))
    if set(bases) != set(accounts) or any(count != 1 for count in bases.values()):
        issues.append({'kind': 'ACCOUNT_POLICY_INTEGRITY_ERROR', 'reason': '账户缺少唯一base政策'})
    records = {table: IndexRows(db, table) for table in
               ('account_policies', 'strategy_decisions', 'model_attempts', 'plans', 'rebalance_tasks')}

    def check(kind, table, key, function):
        def checked():
            try:
                function(records[table][key])
            except (EvidenceChanged, BlockingIOError, InterruptedError, TimeoutError):
                raise
            except (ValueError, OSError, KeyError, TypeError, StopIteration) as error:
                # Account policies and decisions deliberately return their original
                # public error. Inspect the typed cause only at the backup boundary.
                cause = error
                seen = set()
                while cause is not None and id(cause) not in seen:
                    if isinstance(cause, (EvidenceChanged, BlockingIOError, InterruptedError, TimeoutError)):
                        raise cause from None
                    seen.add(id(cause))
                    cause = cause.__cause__ or cause.__context__
                issue = {'kind': 'STRATEGY_INDEX_INTEGRITY_ERROR', 'table': table,
                         'account_id': key[0], 'id': key[1]}
                if unit is not None:
                    raise ValueError('备份策略关系与原件不一致') from None
                issues.append(issue)
            return True
        if unit is None:
            checked()
        else:
            # Replaying a checkpoint still goes through unit() and its budget
            # and file guards. SQLite TEXT keys need no ledger conversion.
            parts = [kind, table, *key]
            if all(type(value) is str for value in parts):
                token = hashlib.sha256(_encoded(parts)).hexdigest()
            else:
                token = digest(parts)
            name = kind + ':' + token
            unit(name, checked)
            return name

    # One fixed DB snapshot per traversal. Keep only a bounded policy set,
    # materialized lazily so a resumed, completed binding reads no policy rows.
    policy_rows = None
    cache_policies = None

    def selected_policy(account_id, target):
        nonlocal policy_rows, cache_policies
        if cache_policies is None:
            count, size = db.execute(
                'SELECT count(*),sum(length(CAST(data AS BLOB))) FROM account_policies'
            ).fetchone()
            cache_policies = 0 < count <= 128 and size <= 2 * 1024 * 1024
            if cache_policies:
                policy_rows = tuple(records['account_policies'].items())
        target = session_date(target)
        rows = policy_rows if policy_rows is not None else records['account_policies'].items()
        applicable = [row for (account, _), row in rows
                      if account == account_id and (row['effective_session'] is None
                                                    or row['effective_session'] <= target)]
        return max(applicable, key=lambda row: (row['effective_session'] or '', row['policy_revision']))

    def original_hash(reference, expected):
        if reference['content_hash'] != expected:
            raise ValueError('索引摘要与原件不一致')
        # Reuse the same authenticated document projection used by the binding closure.
        layout = document_layout(root, reference['path'], expected)
        _document_projection(root, reference['path'], expected, layout, business_only=True, reuse=True)

    def validate_policy(row, table, validator):
        def validate():
            if table == 'strategy_decisions':
                validator(root, row, materialize=False)
            else:
                validator(root, row)
        if archive is None:
            validate()
        else:
            archive.original(table, row, validate)
        if table == 'account_policies' and 's4_amendment' in row:
            from china_stock_sim.ledger.account_policies import verify_s4_parent
            verify_s4_parent(row, records['account_policies'][row['account_id'], row['s4_amendment']['policy_id']])
        if table == 'account_policies' and 'transition' in row:
            verify_transition_chain(row,
                {identity: policy for (account, identity), policy in records['account_policies'].items()
                 if account == row['account_id']},
                {identity: task for (account, identity), task in records['rebalance_tasks'].items()
                 if account == row['account_id']})
        if table == 'account_policies' and row['policy']['strategy_id'] != accounts[row['account_id']]:
            raise ValueError('政策策略与账户登记不一致')

    retry_rows = IndexRows(db, 'job_runs')
    grant_keys = {
        (a, identity) for a, identity in db.execute(
            "SELECT account_id,id FROM job_runs WHERE id GLOB 'llm-retry:*'"
        )
    }

    def retry_grant(row):
        key = (row['account_id'], 'llm-retry:' + row['target_session'])
        if key in grant_keys:
            return retry_rows[key]
        if row.get('retry_authorization_document') is not None:
            raise ValueError('模型续办缺少权威授权')
        return None

    def effective_retry_policy(grant):
        from china_stock_sim.ledger.model_retry import resolve_target_policy

        account = grant['account_id']
        return resolve_target_policy(root, grant, selected_policy(account, grant['target_session']),
                                     records['account_policies'][account, grant['future_policy_id']])

    def validate_grant(grant):
        from china_stock_sim.ledger.model_retry import verify_prior_attempt

        account, target = grant['account_id'], grant['target_session']
        old = records['account_policies'][account, grant['prior_policy_id']]
        effective_retry_policy(grant)
        auth_at = aware_time(grant['authorized_at'])
        decision = records['strategy_decisions'][account, grant['decision_id']]
        prior, _ = read_business_document(root, grant['prior_decision_ref'])
        history = decision['history']
        if (not any(h['document'] == grant['prior_decision_ref'] and h['state'] == 'MODEL_FAILED'
                    for h in history)
                or prior['account_id'] != account or prior['target_session'] != target
                or prior['decision_id'] != grant['decision_id'] or prior['state'] != 'MODEL_FAILED'
                or prior['policy_hash'] != old['policy_hash'] or prior['policy_id'] != old['policy_id']
                or aware_time(prior['recorded_at']) > auth_at):
            raise ValueError('模型续办缺原失败决策历史')
        missing, _ = read_business_document(root, grant['prior_no_plan_document'])
        if (missing.get('kind') != 'NO_PLAN' or missing.get('target_session') != target
                or missing.get('account_id') != account or missing.get('status') != 'MODEL_FAILED'):
            raise ValueError('模型续办缺原缺单回执')
        ids = db.execute("SELECT id FROM model_attempts WHERE account_id=? "
                         "AND json_extract(data,'$.target_session')=? "
                         "ORDER BY json_extract(data,'$.attempt_number')", (account, target))
        attempts = [records['model_attempts'][account, i] for (i,) in ids]
        if not grant['prior_limit'] <= len(attempts) <= grant['new_limit']:
            raise ValueError('模型续办总尝试数不符')
        for n, attempt in enumerate(attempts, 1):
            if type(attempt['attempt_number']) is not int or attempt['attempt_number'] != n:
                raise ValueError('模型续办尝试序号不连续')
            if n <= grant['prior_limit']:
                verify_prior_attempt(grant, attempt)
            elif (attempt.get('retry_authorization_document') != grant['authorization_document']
                    or aware_time(attempt['claimed_at']) < auth_at):
                raise ValueError('模型续办尝试缺少授权')
        awaiting_prepare = decision['document'] == grant['prior_decision_ref']
        if awaiting_prepare and len(attempts) != grant['prior_limit']:
            raise ValueError('模型续办缺新一轮准备')
        if not awaiting_prepare and decision.get('retry_authorization_document') != grant['authorization_document']:
            raise ValueError('新模型决策缺少授权')

    def validate_decision(row):
        grant = retry_grant(row)
        policy = selected_policy(row['account_id'], row['target_session'])
        if grant and row['document'] != grant['prior_decision_ref']:
            policy = effective_retry_policy(grant)
        if (row['policy_id'] != policy['policy_id'] or row['policy_hash'] != policy['policy_hash']
                or canonical(row['policy_document']) != canonical(policy['document'])
                or row['strategy_id'] != policy['policy']['strategy_id']
                or row['strategy_version'] != policy['policy']['strategy_version']
                or row['strategy_implementation_hash'] != policy['definition']['implementation_hash']):
            raise ValueError('决策引用的目标日权威政策不一致')
        bound_plan = records['plans'].get((row['account_id'], row.get('plan_id')))
        bound_attempts = [records['model_attempts'].get((row['account_id'], identity))
                          for identity in row.get('model_attempt_ids', [])]
        binding_hash = digest({'decision': row, 'policy': policy,
                               'plan': bound_plan, 'attempts': bound_attempts})
        if cached_validation(root, 'strategy_index_binding', binding_hash):
            return
        row = resolve_decision_index(root, row)
        original_hash(row['input_document'], row['input_hash'])
        ref = row.get('decision_ref')
        if ref is not None:
            if (ref['decision_id'] != row['decision_id'] or ref['input_hash'] != row['input_hash']
                    or ref['account_policy_id'] != policy['policy_id']
                    or ref['account_policy_hash'] != policy['policy_hash']
                    or canonical(ref['decision_core']) != canonical(row['decision_core'])
                    or canonical(row['proposal']['decision_ref']) != canonical(ref)):
                raise ValueError('决策引用不一致')
            core, _ = read_business_document(root, row['decision_core'])
            if (canonical(core['account_policy']) != canonical(policy['policy'])
                    or digest(core['input_bundle']) != row['input_hash']):
                raise ValueError('决策原件政策或输入不一致')
        for identity in row.get('model_attempt_ids', []):
            attempt = records['model_attempts'][row['account_id'], identity]
            if attempt.get('decision_id') != row['decision_id'] or attempt.get('input_hash') != row['input_hash']:
                raise ValueError('决策所列模型尝试不一致')
        # Only new decision indexes require this link. Historical plans may
        # legitimately predate schema3 and have no strategy_decisions row.
        if row['state'] == 'FROZEN':
            if bound_plan is None:
                raise KeyError((row['account_id'], row['plan_id']))
            plan = resolve_plan(root, bound_plan)
            if bound_plan.get('storage_format') == PLAN_FORMAT and verified_header_cached(root, bound_plan):
                # resolve_plan just authenticated the body. The fields below are unmodified,
                # and the header receipt rechecks the wrapper and every storage dependency.
                body = plan
            else:
                body, _ = read_business_document(root, plan['document'])
            if (ref is None or plan['target_session'] != row['target_session']
                    or plan['provenance_mode'] != 'STRATEGY'
                    or canonical(plan['decision_ref']) != canonical(ref)
                    or canonical(row['plan_document']) != canonical(plan['document'])
                    or body['plan_id'] != row['plan_id'] or body['account_id'] != row['account_id']
                    or body['target_session'] != row['target_session']
                    or canonical(body['decision_ref']) != canonical(ref)):
                raise ValueError('冻结决策与计划不一致')
        references = {}
        for value in (row.get('input_document'), row.get('decision_core'),
                      row.get('document'), policy.get('document'),
                      (bound_plan or {}).get('document')):
            if value is not None:
                references.setdefault(value['path'], set()).add(value['content_hash'])
        closure = document_files(root, references)
        remember_validation(root, 'strategy_index_binding', binding_hash, closure['files'])

    policy_fields = {'account_policy_id', 'account_policy_hash', 'account_policy',
                     'strategy_definition', 'definition_status', 'account_revision_at_claim'}

    def validate_attempt(row):
        grant = retry_grant(row)
        prior_claim = bool(grant and row['attempt_number'] <= grant['prior_limit'])
        policy = (effective_retry_policy(grant) if grant and not prior_claim
                  else selected_policy(row['account_id'], row['target_session']))
        if not policy_fields.intersection(row):
            base = next(p for (account, _), p in records['account_policies'].items()
                        if account == row['account_id'] and p['effective_session'] is None)
            if aware_time(row['claimed_at']) < aware_time(base['policy']['known_at']):
                return  # A pre-migration attempt retains its original schema2 contract.
            raise ValueError('新模型尝试缺少持久政策绑定')
        if (row['account_policy_id'] != policy['policy_id']
                or row['account_policy_hash'] != policy['policy_hash']
                or canonical(row['account_policy']) != canonical(policy['policy'])
                or canonical(row['strategy_definition']) != canonical(policy['definition'])
                or row['definition_status'] != 'REGISTERED'
                or policy['definition'].get('uses_model') is not True
                or row['strategy_id'] != policy['policy']['strategy_id']
                or row['strategy_version'] != policy['policy']['strategy_version']
                or row['model_ref'] != policy['policy']['parameters'].get('model_ref')):
            raise ValueError('模型尝试政策绑定不一致')
        original_hash(row['request_document'], row['request_hash'])
        if row.get('response_document') is not None:
            original_hash(row['response_document'], row['response_hash'])
        elif row['status'] != 'CLAIMED':
            raise ValueError('已完成模型尝试缺少响应原件')
        decision_id = row.get('decision_id')
        if decision_id is None:
            if (any(row.get(key) is not None for key in ('input_hash', 'input_document', 'decision_sequence'))
                    or any(d['account_id'] == row['account_id'] and d['target_session'] == row['target_session']
                           for d in records['strategy_decisions'].values())):
                raise ValueError('独立模型尝试混入决策输入')
            return
        decision = records['strategy_decisions'][row['account_id'], decision_id]
        sequence = row['decision_sequence']
        if prior_claim:
            # The newly prepared decision has another input. Only the exact sealed prefix can
            # refer back to the original preparation in the same decision's authenticated history.
            prior, _ = read_business_document(root, grant['prior_decision_ref'])
            decision = {**prior, 'history': decision['history']}
        if (decision['target_session'] != row['target_session']
                or decision['input_hash'] != row['input_hash']
                or decision['policy_id'] != row['account_policy_id']
                or decision['policy_hash'] != row['account_policy_hash']
                or canonical(decision['input_document']) != canonical(row['input_document'])
                or decision['account_revision'] != row['account_revision_at_claim']
                or type(sequence) is not int or not 1 <= sequence <= decision['sequence']):
            raise ValueError('模型尝试引用的决策输入不一致')
        original_hash(row['input_document'], row['input_hash'])
        history = next(item for item in decision['history'] if item['sequence'] == sequence)
        prepared, _ = read_business_document(root, history['document'])
        if (prepared['state'] != 'PREPARED' or prepared['decision_id'] != decision_id
                or prepared['input_hash'] != row['input_hash']
                or prepared['policy_hash'] != row['account_policy_hash']
                or row['status'] == 'SUCCEEDED' and row.get('accepted_decision_id') != decision_id):
            raise ValueError('模型尝试与准备时原件不一致')

    def walk(kind, table, function):
        def visit(key):
            return check(kind, table, key, function)
        if archive is not None:
            archive.walk(kind, records[table], visit)
        else:
            for key in records[table]:
                visit(key)

    for table in records:
        walk('format', table, lambda row: None)
    for table, validator in (('account_policies', verified_policy),
                             ('strategy_decisions', verify_decision_record)):
        walk('original', table, lambda row, t=table, v=validator: validate_policy(row, t, v))
    if grant_keys:
        records['job_runs'] = retry_rows
        for key in sorted(grant_keys):
            check('binding', 'job_runs', key, validate_grant)
    walk('binding', 'strategy_decisions', validate_decision)
    walk('binding', 'model_attempts', validate_attempt)
    return issues


def _archive_flags(folder):
    if (folder / 'failure.json').exists():
        raise ValueError('备份尝试已记录失败')
    for suffix in ('-wal', '-shm', '-journal'):
        path = folder / ('ledger.sqlite3' + suffix)
        if path.exists() or path.is_symlink():
            raise ValueError('备份快照包含未绑定SQLite旁文件')


def _archive_header(service, backup_id):
    if (not isinstance(backup_id, str) or not backup_id or backup_id in {'.', '..'}
            or Path(backup_id).name != backup_id):
        raise ValueError('无效备份身份')
    folder = owned_regular(service.root, f'data/backups/ledger/{backup_id}')
    _archive_flags(folder)
    path = owned_regular(folder, 'manifest.json')
    before = file_identity(path)
    raw = path.read_bytes()
    if file_identity(path) != before:
        raise EvidenceChanged('manifest.json')
    manifest = json.loads(raw)
    reject_credentials(manifest)
    if manifest['backup_id'] != backup_id or manifest['state'] not in {'COMPLETE', 'PARTIAL'}:
        raise ValueError('备份清单身份或状态无效')
    info = {'path': 'manifest.json', 'sha256': hashlib.sha256(raw).hexdigest(), 'file_identity': before}
    return folder, manifest, info


def _verify_archive(service, backup_id, folder, manifest, manifest_info, progress=None, inherited=None):
    import tomllib

    from china_stock_sim.ledger import maintenance as m

    unit = progress.unit if progress is not None else lambda _, function: function()
    expected_units = set()

    def run(key, function):
        expected_units.add(key)
        return unit(key, function)

    reusable, old_files = inherited or (set(), {})
    archive_prefix = str(folder.relative_to(service.root)) + '/'
    evidence_prefix = archive_prefix + 'evidence/'
    core_files = [manifest_info]
    if progress is not None:
        progress.guard(folder, manifest_info)

    def core():
        info = run('core:database', lambda: m._verified_backup_file(
            folder, 'ledger.sqlite3', manifest['database_sha256']))
        if info['path'] != 'ledger.sqlite3' or info['sha256'] != manifest['database_sha256']:
            raise ValueError('备份数据库单元身份不符')
        core_files.append(info)
        if progress is not None:
            progress.guard(folder, info)
        configuration = manifest.get('configuration', {}).get('files')
        if not isinstance(configuration, list) or not configuration:
            raise ValueError('备份缺少自身配置')
        allowed = {f'configs/{name}' for name in m.BACKUP_CONFIGS}
        seen, default = set(), None
        for item in configuration:
            relative = item['path']
            if relative not in allowed or relative in seen:
                raise ValueError('备份配置路径未知或重复')
            seen.add(relative)

            def verify_config(item=item):
                info = m._verified_backup_file(folder, 'configuration/' + item['path'], item['sha256'])
                parsed = tomllib.loads(owned_regular(folder, info['path']).read_text(encoding='utf-8'))
                reject_credentials(parsed)
                if file_identity(owned_regular(folder, info['path'])) != info['file_identity']:
                    raise EvidenceChanged(info['path'])
                return {'info': info, 'parsed': parsed}

            saved = run('core:configuration:' + digest(item), verify_config)
            info, parsed = saved['info'], saved['parsed']
            if info['path'] != 'configuration/' + relative or info['sha256'] != item['sha256']:
                raise ValueError('备份配置单元身份不符')
            core_files.append(info)
            if progress is not None:
                progress.guard(folder, info)
            if relative == 'configs/default.toml':
                default = parsed
        if default is None:
            raise ValueError('备份缺少必要配置')
        configured = local_path(folder / 'configuration', default['paths']['database'])
        if not configured.is_relative_to(folder / 'configuration/data/state'):
            raise ValueError('备份自身账本路径无效')

        def database_structure():
            with closing(readonly_connection(folder / 'ledger.sqlite3')) as db:
                db.execute('BEGIN')
                version = check_schema(db, legacy=True)
                if version != manifest['schema_version']:
                    raise ValueError('备份结构版本不符')
                validate_accounts(db, None)
                balances = dict(db.execute(
                    'SELECT account_id,SUM(amount_fen) FROM cash_entries GROUP BY account_id'))
                if balances != manifest['balances_fen']:
                    raise ValueError('备份账户余额不符')
            return version

        return run('core:database_structure', database_structure)

    if 'core' in reusable:
        version = manifest['schema_version']
        relative = ['ledger.sqlite3', *('configuration/' + item['path'] for item in manifest['configuration']['files'])]
        for name in relative:
            core_files.append({**old_files[archive_prefix + name], 'path': name})
    else:
        version = _phase(progress, 'core', core)
    if type(version) is not int or version != manifest['schema_version']:
        raise ValueError('备份结构单元身份不一致')
    evidence = manifest['evidence']

    def members():
        if progress is None:
            return m._backup_evidence_layouts(folder / 'evidence', evidence['files'])
        layouts, physical = {}, {}
        for index, item in enumerate(evidence['files']):
            relative = item['path']
            if relative in layouts:
                raise ValueError('备份证据清单重复')
            layout = run('member:' + str(index) + ':' + digest(item),
                         lambda item=item: m.backup_member_layout(folder / 'evidence', item))
            if layout['path'] != relative:
                raise ValueError('备份成员续办身份不一致')
            layouts[relative] = layout
            candidates = [{'path': relative, 'sha256': layout['physical_sha256'],
                           'file_identity': layout['file_identity']}]
            candidates += layout['storage_dependencies']
            for dependency in candidates:
                previous = physical.get(dependency['path'])
                if previous and previous['sha256'] != dependency['sha256']:
                    raise ValueError('备份压缩表示存在冲突依赖')
                physical[dependency['path']] = dependency
                progress.guard(folder / 'evidence', dependency)
        return layouts, physical

    if 'members' in reusable:
        archived = {path[len(evidence_prefix):]: {**item, 'path': path[len(evidence_prefix):]}
                    for path, item in old_files.items() if path.startswith(evidence_prefix)}
        member_count = len(evidence['files'])
    else:
        layouts, archived = _phase(progress, 'members', members)
        member_count = len(layouts)
    # The outer scope owns the live progress and proof. Only verified bytes
    # within this one sealed evidence tree may be shared across archive units.
    with (closing(readonly_connection(folder / 'ledger.sqlite3')) as db,
          verification_scope(folder / 'evidence', persist=False)):
        db.execute('BEGIN')

        def strategy():
            issues = (m._strategy_integrity(folder / 'evidence', db) if progress is None else
                      strategy_integrity(folder / 'evidence', db, unit=run, archive=ArchiveStrategy(
                          folder / 'evidence', progress, archived, manifest['database_sha256'], expected_units)))
            if issues:
                raise ValueError('备份政策或决策索引与原件不一致')

        if 'strategy' not in reusable:
            _phase(progress, 'strategy', strategy)
        closure = None if {'closure', 'members'} <= reusable else _phase(progress, 'closure', lambda: (
            m._ledger_closure(folder / 'evidence', db) if progress is None else
            ledger_closure(folder / 'evidence', db, progress=progress)))

    def finish():
        _archive_flags(folder)
        if progress is not None:
            if inherited is not None:
                # Discard units actually superseded by earlier authenticated phases.
                progress.data['results'] = {k: v for k, v in progress.data['results'].items() if k in expected_units}
            if set(progress.data['results']) != expected_units:
                progress.clear()
                raise InvalidProgress
            progress._check_guards()
            if progress.data['binding']['validator'] != verification_identity():
                raise ValueError('备份核验器在续办期间变化')
        if closure is not None and any(archived.get(item['path'], {}).get('sha256') != item['sha256'] for item in closure['files']):
            raise ValueError('备份清单遗漏账本引用原件')
        market = evidence['market_snapshots']
        covered_snapshots = {identity for row in market if row.get('verified')
            for identity in ([row['snapshot_id']] if row.get('snapshot_id') else row.get('snapshot_ids', []))}
        covered_observations = {identity for row in market if row.get('verified')
                                for identity in row.get('observation_ids', [])}
        incomplete = (manifest['state'] != 'COMPLETE' or evidence.get('state') != 'COMPLETE'
            or bool(evidence['issues']) or (closure is not None and
                (not closure['snapshots'] <= covered_snapshots or not closure['observations'] <= covered_observations))
            or any(row.get('verified') is not True for row in market))
        # This verifies the original read/hash guards again; no fresh unknown
        # stamp can be blessed simply because earlier phases passed.
        validator_sources.require_current()
        m._remember_backup(service.root, folder, manifest, core_files=core_files,
                           evidence_files=archived.values(), remember=not incomplete, rules=validator_sources.sealed_rules())
        validator_sources.require_current()
        return {'backup_id': backup_id, 'read_only': progress is None,
                'state': 'PARTIAL' if incomplete else 'READY', 'schema_version': version,
                'evidence_file_count': member_count, 'market_archive_required': bool(market),
                'manifest': str((folder / 'manifest.json').relative_to(service.root)),
                'manifest_sha256': manifest_info['sha256']}

    return _phase(progress, 'final', finish)


def _inherited_phases(service, backup_id, manifest, progress=None):
    rules = validator_sources.sealed_rules()
    for proof, reusable in backup_proofs.transferable(service.root, backup_id, digest(manifest), rules):
        try:
            files = backup_proofs.verified_members(service.root, proof, progress, manifest)
        except (backup_proofs.ArchiveMemberInvalid, EvidenceChanged, InterruptedError, BlockingIOError, TimeoutError):
            raise
        except (KeyError, ValueError, TypeError, OSError):
            continue
        return reusable, files
    return None


def verify_archive(service, backup_id):
    """The existing full, zero-write public verification contract."""
    from china_stock_sim.ledger import maintenance as m

    result = {'backup_id': backup_id, 'read_only': True}
    try:
        validator_sources.require_current()
        folder, manifest, info = _archive_header(service, backup_id)
        if cached_validation(service.root, m.BACKUP_VALIDATION_KIND, digest(manifest)):
            if file_identity(owned_regular(folder, 'manifest.json')) != info['file_identity']:
                raise EvidenceChanged('manifest.json')
            _archive_flags(folder)
            validator_sources.require_current()
            return m._backup_result(service.root, folder, manifest, info['sha256'])
        inherited = _inherited_phases(service, backup_id, manifest)
        if inherited:
            return _verify_archive(service, backup_id, folder, manifest, info, inherited=inherited)
        return _verify_archive(service, backup_id, folder, manifest, info)
    except validator_sources.ReleaseChanged:
        return {**result, 'state': 'WAITING', 'reason': 'BACKUP_VALIDATOR_RELEASE_CHANGED'}
    except (EvidenceChanged, BlockingIOError, InterruptedError, TimeoutError):
        return {**result, 'state': 'WAITING', 'reason': 'BACKUP_RECHECK_REQUIRED'}
    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError, AttributeError, LedgerError):
        return {**result, 'state': 'INTEGRITY_ERROR', 'reason': 'BACKUP_ARCHIVE_UNAVAILABLE'}


def verify_archive_step(service, backup_id, *, budget_seconds):
    """Explicit derived-state writer; archive and financial bytes remain untouched."""
    from china_stock_sim.ledger import maintenance as m

    result = {'backup_id': backup_id, 'read_only': False}
    if (isinstance(budget_seconds, bool) or not isinstance(budget_seconds, (int, float))
            or not math.isfinite(budget_seconds) or budget_seconds < 0):
        return {**result, 'state': 'INVALID_INPUT', 'reason': 'INVALID_BUDGET'}
    if budget_seconds == 0:
        return {**result, 'state': 'WAITING', 'reason': 'BACKUP_VERIFICATION_BUDGET_EXHAUSTED',
                'budget_exhausted': True, 'verification_phase': 'core',
                'verification_progress': {'units_this_call': 0, 'resumed': False}}
    started, wall_started = monotonic(), wall_time()
    deadline = started + budget_seconds
    progress = None
    try:
        validator_sources.require_current()
        with _progress_lock(service.root), verification_scope(service.root, persist=True):
            folder, manifest, info = _archive_header(service, backup_id)
            binding = {'root': str(Path(service.root).resolve()), 'backup_id': backup_id,
                       'manifest_sha256': info['sha256'], 'manifest_digest': digest(manifest),
                       'manifest_identity': info['file_identity'], 'validator': verification_identity(),
                       'rules': validator_sources.sealed_rules()}
            from china_stock_sim.ledger.decision_evidence import check_sealed_proof
            progress_error = None
            try:
                progress = Progress(service.root, backup_id, deadline, binding, started, wall_started)
            except ProgressUnavailable as exc:
                progress_error = exc  # A sound published proof can supersede a damaged cursor.
            checked, signature = check_sealed_proof(service.root, binding['manifest_digest'], backup_id,
                expired=lambda: max(monotonic() - started, wall_time() - wall_started) >= budget_seconds,
                rejected=progress.data.get('rejected_proof') if progress else None)
            if isinstance(checked, dict):
                return {**result, 'state': 'WAITING', 'reason': 'BACKUP_VERIFICATION_BUDGET_EXHAUSTED',
                        'budget_exhausted': True, 'verification_phase': 'members',
                        'verification_progress': {**checked, 'slice_elapsed_ms': round((monotonic()-started)*1000)}}
            if checked:
                validator_sources.require_current()
                _archive_flags(folder)
                if file_identity(owned_regular(folder, 'manifest.json')) != info['file_identity']:
                    raise EvidenceChanged('manifest.json')
                try:
                    backup_progress_segments.retire(_progress_path(service.root, backup_id))
                except (OSError, ValueError):
                    pass
                cleanup = _cleanup_progress(service.root, deadline)
                return {**m._backup_result(service.root, folder, manifest, info['sha256']), 'read_only': False,
                        'verification_phase': 'cached', 'verification_progress': {
                            'proof_reused': True, 'durable_proof': True, 'progress_cleanup': cleanup}}
            if progress_error:
                raise progress_error
            if signature:
                progress.data['rejected_proof'] = signature
            try:
                try:
                    inherited = _inherited_phases(service, backup_id, manifest, progress)
                    if inherited:
                        answer = _verify_archive(service, backup_id, folder, manifest, info, progress, inherited)
                    else:
                        answer = _verify_archive(service, backup_id, folder, manifest, info, progress)
                except Paused:
                    try:
                        progress.save()
                    except validator_sources.ReleaseChanged:
                        raise
                    except OSError:
                        raise ProgressUnavailable('BACKUP_PROGRESS_UNAVAILABLE') from None
                    return {**result, 'state': 'WAITING', 'reason': 'BACKUP_VERIFICATION_BUDGET_EXHAUSTED',
                            'budget_exhausted': True, 'verification_phase': progress.phase,
                            'verification_progress': progress.summary()}
            except EvidenceChanged as exc:
                waiting = {**result, 'state': 'WAITING', 'reason': 'BACKUP_EVIDENCE_CHANGED',
                           'verification_phase': progress.phase if progress else 'core',
                           'verification_progress': exc.details}
                if progress is not None:
                    try:
                        return {**result, **progress.wait_for_stable_evidence(exc)}
                    except (EvidenceChanged, ProgressUnavailable, OSError):
                        pass  # Prior durable checkpoint will recheck its guards on the next call.
                return waiting
            durable = (answer['state'] == 'READY' and cached_validation(
                service.root, m.BACKUP_VALIDATION_KIND, digest(manifest), persistent_only=True))
            retained = False
            cleanup = None
            if durable:
                progress.clear()
                cleanup = _cleanup_progress(service.root, deadline)
            else:
                # Successful validation is authoritative for this call even if
                # derived proof publication failed. Preserve all completed work
                # for a later final-publication retry instead of rereading it.
                try:
                    progress.save()
                    retained = True
                except (OSError, ProgressUnavailable):
                    pass
            validator_sources.require_current()
            return {**answer, 'verification_phase': 'complete',
                    'verification_progress': {**progress.summary(),
                        'reused_phases': sorted(inherited[0]) if inherited else [],
                        'durable_proof': durable, 'completed_progress_retained': retained,
                        'progress_cleanup': cleanup}}
    except validator_sources.ReleaseChanged:
        return {**result, 'state': 'WAITING', 'reason': 'BACKUP_VALIDATOR_RELEASE_CHANGED'}
    except EvidenceChanged as exc:
        return {**result, 'state': 'WAITING', 'reason': 'BACKUP_EVIDENCE_CHANGED',
                'verification_progress': exc.details}
    except (BlockingIOError, InterruptedError, TimeoutError):
        return {**result, 'state': 'WAITING', 'reason': 'BACKUP_IO_PENDING'}
    except ProgressUnavailable as exc:
        if isinstance(exc, InvalidProgress):
            if progress is not None:
                progress.clear()
            else:
                _retire_invalid_cursor(service.root, backup_id, exc)
        return {**result, 'state': 'WAITING', 'reason': str(exc), 'budget_exhausted': False,
                'verification_phase': progress.phase if progress else 'core',
                'verification_progress': progress.summary() if progress else {'units_this_call': 0}}
    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError, AttributeError, LedgerError):
        return {**result, 'state': 'INTEGRITY_ERROR', 'reason': 'BACKUP_ARCHIVE_UNAVAILABLE',
                'verification_phase': progress.phase if progress else 'core'}
