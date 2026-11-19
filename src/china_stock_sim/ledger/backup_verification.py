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
from collections import deque
from collections.abc import Mapping
from contextlib import closing, contextmanager
from pathlib import Path
from time import monotonic

from china_stock_sim.common import evidence_objects
from china_stock_sim.config import local_path
from china_stock_sim.ledger.backup_links import identity as regular_identity
from china_stock_sim.ledger.backup_links import owned_regular
from china_stock_sim.ledger.decision_evidence import (
    business_references,
    cached_validation,
    read_business_document,
    remember_validation,
    verification_identity,
    verification_scope,
)
from china_stock_sim.ledger.document_objects import document_layout, file_identity
from china_stock_sim.ledger.kernel import LedgerError, canonical, digest, reject_credentials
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
    pending, count = [value], 0
    while pending:
        current = pending.pop()
        count += 1
        if count > MAX_PROGRESS_ITEMS:
            raise ProgressUnavailable('BACKUP_PROGRESS_LIMIT')
        if isinstance(current, dict):
            pending.extend(current.keys())
            pending.extend(current.values())
        elif isinstance(current, (list, tuple, set)):
            pending.extend(current)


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
        elif isinstance(key, str) and key.startswith('strategy:'):
            valid = checksum(key.removeprefix('strategy:')) and result is True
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
                    saved = envelope['progress']
                    _bounded(saved)
                    if (set(envelope) != {'sha256', 'progress'}
                            or envelope['sha256'] != hashlib.sha256(_encoded(saved)).hexdigest()
                            or set(saved) != {'schema', 'binding', 'results', 'guards', 'closure', 'completed_units'}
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


class Progress:
    def __init__(self, root, backup_id, deadline, binding, started=None):
        self.root, self.backup_id, self.deadline = Path(root).resolve(), backup_id, deadline
        try:
            self.path = _progress_path(root, backup_id)
        except (OSError, ValueError):
            raise ProgressUnavailable('BACKUP_PROGRESS_UNAVAILABLE') from None
        self.phase = 'core'
        self.started = monotonic() if started is None else started
        self.units_this_call = 0
        self.reused = 0
        self.resumed = False
        self.invalidation = None
        self.data = {'schema': PROGRESS_SCHEMA, 'binding': binding, 'results': {},
                     'guards': {}, 'closure': None, 'completed_units': 0}
        raw = _read_progress(root, backup_id)
        try:
            if raw is not None:
                value = json.loads(raw)
                saved = value['progress']
                _bounded(saved)
                if (value['sha256'] != hashlib.sha256(_encoded(saved)).hexdigest()
                        or saved['schema'] != PROGRESS_SCHEMA or saved['binding'] != binding
                        or not isinstance(saved['results'], dict)
                        or not isinstance(saved['guards'], dict)
                        or type(saved['completed_units']) is not int
                        or not 0 <= saved['completed_units'] <= MAX_PROGRESS_UNITS
                        or len(saved['results']) > MAX_PROGRESS_UNITS):
                    raise ValueError('progress binding')
                _progress_shape(saved)
                self._check_guards(saved['guards'])
                self.data, self.resumed = saved, True
        except ProgressUnavailable as exc:
            if str(exc) == 'BACKUP_PROGRESS_UNAVAILABLE' or isinstance(exc, InvalidProgress):
                raise
            self.invalidation = 'PROGRESS_OR_DEPENDENCY_CHANGED'
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            self.invalidation = 'PROGRESS_OR_DEPENDENCY_CHANGED'

    def _check_guards(self, guards=None):
        for relative, guard in (self.data['guards'] if guards is None else guards).items():
            if file_identity(owned_regular(self.root, relative)) != guard:
                raise ValueError('续办依赖身份已变化')

    def guard(self, folder, info):
        relative = str((folder / info['path']).relative_to(self.root))
        guard = info['file_identity']
        if file_identity(owned_regular(self.root, relative)) != guard:
            raise ValueError('备份核验单元完成后依赖变化')
        prior = self.data['guards'].get(relative)
        if prior is not None and prior != guard:
            raise ValueError('同一备份依赖发生变化')
        self.data['guards'][relative] = guard

    def before(self, phase=None):
        if phase is not None:
            self.phase = phase
        # A positive call admits one bounded work unit, including the mandatory
        # header/guard replay that precedes it. Otherwise a tiny slice could
        # repeatedly expire in replay and never reach its first unfinished unit.
        if monotonic() >= self.deadline and self.units_this_call > 0:
            raise Paused

    def completed(self):
        self.units_this_call += 1
        self.data['completed_units'] += 1
        if self.data['completed_units'] > MAX_PROGRESS_UNITS:
            raise ProgressUnavailable('BACKUP_PROGRESS_LIMIT')

    def unit(self, key, function):
        self.before()
        if key in self.data['results']:
            self.reused += 1
            return self.data['results'][key]
        result = function()
        self.data['results'][key] = result
        self.completed()
        return result

    def save(self):
        _bounded(self.data)
        body = _encoded(self.data)
        if len(body) + 128 > MAX_PROGRESS_BYTES:
            raise ProgressUnavailable('BACKUP_PROGRESS_LIMIT')
        raw = b'{"sha256":' + json.dumps(hashlib.sha256(body).hexdigest()).encode() + b',"progress":' + body + b'}\n'
        self._check_guards()
        try:
            path = _progress_path(self.root, self.backup_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix='.backup-progress-', dir=path.parent)
        except (OSError, ValueError):
            raise ProgressUnavailable('BACKUP_PROGRESS_UNAVAILABLE') from None
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def clear(self):
        try:
            _progress_path(self.root, self.backup_id).unlink(missing_ok=True)
            return True
        except (OSError, ValueError):
            pass  # A completed verification does not depend on cache cleanup.
        return False

    def summary(self):
        return {'resumed': self.resumed, 'units_completed': self.data['completed_units'],
                'units_this_call': self.units_this_call, 'units_reused': self.reused,
                'invalidation': self.invalidation,
                'slice_elapsed_seconds': round(monotonic() - self.started, 6),
                'slice_overrun_seconds': round(max(0, monotonic() - self.deadline), 6)}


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
    # A cursor alone is not completion evidence. Reconcile its exact row prefix
    # against the immutable, hash-checked database before accepting skipped work.
    if progress is not None:
        expected = []
        for index, table in enumerate(tables):
            if index > state['table_index']:
                break
            query = f'SELECT rowid,data FROM {table}'
            args = ()
            if index == state['table_index']:
                if state['rowid'] is None:
                    break
                query += ' WHERE rowid<=?'
                args = (state['rowid'],)
            for row in db.execute(query + ' ORDER BY rowid', args):
                expected.append([table, row['rowid'], hashlib.sha256(row['data'].encode()).hexdigest()])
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
            state['rows'].append([table, row['rowid'], hashlib.sha256(row['data'].encode()).hexdigest()])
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
            except LedgerError:
                raise
            except (OSError, ValueError):
                # The streaming layout guard precedes the public reader; retain
                # that reader's exact logical-path diagnostic on this preflight.
                raise LedgerError('INTEGRITY_ERROR', '业务决策原件缺失、路径无效或内容损坏',
                                  path=relative) from None
            body, info = read_business_document(root, {'path': relative, 'content_hash': expected})
            projection = _projection(body, business_only=business_only)
            discovered = projection
            del body
            if file_identity(owned_regular(root, relative)) != layout['file_identity']:
                raise ValueError('备份业务原件在核验期间变化')
            _add_file(state, {**info, 'file_identity': layout['file_identity']}, root, progress)
            for dependency in layout['storage_dependencies']:
                if file_identity(owned_regular(root, dependency['path'])) != dependency['file_identity']:
                    raise ValueError('备份CAS依赖在核验期间变化')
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
                raise ValueError('备份CAS核验期间变化')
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


def strategy_integrity(root, db, *, unit=None):
    """Same policy/decision/attempt checks, with no all-history index materialization."""
    from china_stock_sim.common.strategy_transitions import verify_transition_chain
    from china_stock_sim.ledger.account_policies import verified_policy
    from china_stock_sim.ledger.plan_storage import resolve_plan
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
            except (ValueError, OSError, KeyError, TypeError, StopIteration):
                issue = {'kind': 'STRATEGY_INDEX_INTEGRITY_ERROR', 'table': table,
                         'account_id': key[0], 'id': key[1]}
                if unit is not None:
                    raise ValueError('备份策略关系与原件不一致') from None
                issues.append(issue)
            return True
        if unit is None:
            checked()
        else:
            unit('strategy:' + digest([kind, table, *key]), checked)

    def selected_policy(account_id, target):
        target = session_date(target)
        applicable = [row for (account, _), row in records['account_policies'].items()
                      if account == account_id and (row['effective_session'] is None
                                                    or row['effective_session'] <= target)]
        return max(applicable, key=lambda row: (row['effective_session'] or '', row['policy_revision']))

    def original_hash(reference, expected):
        body, _ = read_business_document(root, reference)
        if digest(body) != expected:
            raise ValueError('索引摘要与原件不一致')
        return body

    def validate_policy(row, table, validator):
        if table == 'strategy_decisions':
            validator(root, row, materialize=False)
        else:
            validator(root, row)
        if table == 'account_policies' and 'transition' in row:
            verify_transition_chain(row,
                {identity: policy for (account, identity), policy in records['account_policies'].items()
                 if account == row['account_id']},
                {identity: task for (account, identity), task in records['rebalance_tasks'].items()
                 if account == row['account_id']})
        if table == 'account_policies' and row['policy']['strategy_id'] != accounts[row['account_id']]:
            raise ValueError('政策策略与账户登记不一致')

    def validate_decision(row):
        policy = selected_policy(row['account_id'], row['target_session'])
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
            plan = resolve_plan(root, records['plans'][row['account_id'], row['plan_id']])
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
        policy = selected_policy(row['account_id'], row['target_session'])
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

    for table, rows in records.items():
        for key in rows:
            check('format', table, key, lambda row: None)
    for table, validator in (('account_policies', verified_policy),
                             ('strategy_decisions', verify_decision_record)):
        for key in records[table]:
            check('original', table, key,
                  lambda row, t=table, v=validator: validate_policy(row, t, v))
    for key in records['strategy_decisions']:
        check('binding', 'strategy_decisions', key, validate_decision)
    for key in records['model_attempts']:
        check('binding', 'model_attempts', key, validate_attempt)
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
        raise ValueError('备份清单在读取期间变化')
    manifest = json.loads(raw)
    reject_credentials(manifest)
    if manifest['backup_id'] != backup_id or manifest['state'] not in {'COMPLETE', 'PARTIAL'}:
        raise ValueError('备份清单身份或状态无效')
    info = {'path': 'manifest.json', 'sha256': hashlib.sha256(raw).hexdigest(), 'file_identity': before}
    return folder, manifest, info


def _verify_archive(service, backup_id, folder, manifest, manifest_info, progress=None):
    import tomllib

    from china_stock_sim.ledger import maintenance as m

    unit = progress.unit if progress is not None else lambda _, function: function()
    expected_units = set()

    def run(key, function):
        expected_units.add(key)
        return unit(key, function)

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
                    raise ValueError('备份配置在读取期间变化')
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

    layouts, archived = _phase(progress, 'members', members)
    with closing(readonly_connection(folder / 'ledger.sqlite3')) as db:
        db.execute('BEGIN')

        def strategy():
            issues = (m._strategy_integrity(folder / 'evidence', db) if progress is None else
                      strategy_integrity(folder / 'evidence', db, unit=run))
            if issues:
                raise ValueError('备份政策或决策索引与原件不一致')

        _phase(progress, 'strategy', strategy)
        closure = _phase(progress, 'closure', lambda: (
            m._ledger_closure(folder / 'evidence', db) if progress is None else
            ledger_closure(folder / 'evidence', db, progress=progress)))

    def finish():
        _archive_flags(folder)
        if progress is not None:
            if set(progress.data['results']) != expected_units:
                progress.clear()
                raise InvalidProgress
            progress._check_guards()
            if progress.data['binding']['validator'] != verification_identity():
                raise ValueError('备份核验器在续办期间变化')
        if any(archived.get(item['path'], {}).get('sha256') != item['sha256'] for item in closure['files']):
            raise ValueError('备份清单遗漏账本引用原件')
        market = evidence['market_snapshots']
        covered_snapshots = {identity for row in market if row.get('verified')
            for identity in ([row['snapshot_id']] if row.get('snapshot_id') else row.get('snapshot_ids', []))}
        covered_observations = {identity for row in market if row.get('verified')
                                for identity in row.get('observation_ids', [])}
        incomplete = (manifest['state'] != 'COMPLETE' or evidence.get('state') != 'COMPLETE'
            or bool(evidence['issues']) or not closure['snapshots'] <= covered_snapshots
            or not closure['observations'] <= covered_observations
            or any(row.get('verified') is not True for row in market))
        # This verifies the original read/hash guards again; no fresh unknown
        # stamp can be blessed simply because earlier phases passed.
        m._remember_backup(service.root, folder, manifest, core_files=core_files,
                           evidence_files=archived.values(), remember=not incomplete)
        return {'backup_id': backup_id, 'read_only': progress is None,
                'state': 'PARTIAL' if incomplete else 'READY', 'schema_version': version,
                'evidence_file_count': len(layouts), 'market_archive_required': bool(market),
                'manifest': str((folder / 'manifest.json').relative_to(service.root)),
                'manifest_sha256': manifest_info['sha256']}

    return _phase(progress, 'final', finish)


def verify_archive(service, backup_id):
    """The existing full, zero-write public verification contract."""
    from china_stock_sim.ledger import maintenance as m

    result = {'backup_id': backup_id, 'read_only': True}
    try:
        folder, manifest, info = _archive_header(service, backup_id)
        if cached_validation(service.root, m.BACKUP_VALIDATION_KIND, digest(manifest)):
            if file_identity(owned_regular(folder, 'manifest.json')) != info['file_identity']:
                raise ValueError('备份清单在读取后变化')
            return m._backup_result(service.root, folder, manifest)
        return _verify_archive(service, backup_id, folder, manifest, info)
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
    started = monotonic()
    deadline = started + budget_seconds
    progress = None
    try:
        with _progress_lock(service.root), verification_scope(service.root, persist=True):
            folder, manifest, info = _archive_header(service, backup_id)
            if cached_validation(service.root, m.BACKUP_VALIDATION_KIND, digest(manifest),
                                 persistent_only=True):
                if file_identity(owned_regular(folder, 'manifest.json')) != info['file_identity']:
                    raise ValueError('备份清单在读取后变化')
                try:
                    _progress_path(service.root, backup_id).unlink(missing_ok=True)
                except (OSError, ValueError):
                    pass
                cleanup = _cleanup_progress(service.root, deadline)
                return {**m._backup_result(service.root, folder, manifest), 'read_only': False,
                        'verification_phase': 'cached', 'verification_progress': {
                            'proof_reused': True, 'durable_proof': True, 'progress_cleanup': cleanup}}
            binding = {'root': str(Path(service.root).resolve()), 'backup_id': backup_id,
                       'manifest_sha256': info['sha256'], 'manifest_digest': digest(manifest),
                       'manifest_identity': info['file_identity'], 'validator': verification_identity()}
            progress = Progress(service.root, backup_id, deadline, binding, started)
            try:
                answer = _verify_archive(service, backup_id, folder, manifest, info, progress)
            except Paused:
                try:
                    progress.save()
                except OSError:
                    raise ProgressUnavailable('BACKUP_PROGRESS_UNAVAILABLE') from None
                return {**result, 'state': 'WAITING', 'reason': 'BACKUP_VERIFICATION_BUDGET_EXHAUSTED',
                        'budget_exhausted': True, 'verification_phase': progress.phase,
                        'verification_progress': progress.summary()}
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
            return {**answer, 'verification_phase': 'complete',
                    'verification_progress': {**progress.summary(),
                        'durable_proof': durable, 'completed_progress_retained': retained,
                        'progress_cleanup': cleanup}}
    except ProgressUnavailable as exc:
        if isinstance(exc, InvalidProgress):
            if progress is not None:
                progress.clear()
            else:
                try:
                    _progress_path(service.root, backup_id).unlink(missing_ok=True)
                except (OSError, ValueError):
                    pass
        return {**result, 'state': 'WAITING', 'reason': str(exc), 'budget_exhausted': False,
                'verification_phase': progress.phase if progress else 'core',
                'verification_progress': progress.summary() if progress else {'units_this_call': 0}}
    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError, AttributeError, LedgerError):
        return {**result, 'state': 'INTEGRITY_ERROR', 'reason': 'BACKUP_ARCHIVE_UNAVAILABLE',
                'verification_phase': progress.phase if progress else 'core'}
