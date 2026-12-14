"""Read-only export of verified immutable snapshot/source dependencies for backups."""

import hashlib
import json
import stat
import sys
from collections import OrderedDict
from pathlib import Path
from threading import Lock

from china_stock_sim.config import local_path
from china_stock_sim.market.repository import CorruptData
from china_stock_sim.market.storage import digest

_SOURCE_MEMO_CAP = 150_000
_SOURCE_MEMO_BYTES = 64 * 1024 * 1024


def _source_size(value):
    """Charge retained metadata, counting shared strings again rather than undercounting."""
    size = sys.getsizeof(value)
    if isinstance(value, dict):
        return size + sum(_source_size(k) + _source_size(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return size + sum(_source_size(item) for item in value)
    if isinstance(value, int):
        # A witnessed link can replace the ctime on a hit. Reserve a full 64-bit field.
        return max(size, 40)
    if value is None or isinstance(value, str):
        return size
    raise TypeError('unsupported source metadata')


class _SourceMemo:
    """Per-repository LRU. Eviction never removes files from an export in progress."""

    def __init__(self):
        self._entries = OrderedDict()
        self._lock = Lock()
        self.charged_bytes = 0

    def __len__(self):
        return len(self._entries)

    def __iter__(self):
        return iter(self._entries)

    def get(self, key):
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
                return entry[0]
        return None

    def put(self, key, value):
        try:
            # Allow for the ordered mapping node, (value, charge) and charge object.
            charge = 256 + _source_size(key) + _source_size(value)
        except (TypeError, OverflowError, RecursionError):
            charge = None
        with self._lock:
            previous = self._entries.pop(key, None)
            if previous is not None:
                self.charged_bytes -= previous[1]
            if charge is None or charge > _SOURCE_MEMO_BYTES or _SOURCE_MEMO_CAP <= 0:
                return
            while (len(self._entries) >= _SOURCE_MEMO_CAP
                   or self.charged_bytes + charge > _SOURCE_MEMO_BYTES):
                _, (_, removed) = self._entries.popitem(last=False)
                self.charged_bytes -= removed
            self._entries[key] = (value, charge)
            self.charged_bytes += charge

    def clear(self):
        with self._lock:
            self._entries.clear()
            self.charged_bytes = 0


def _stamp(path):
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError('行情证据不是常规文件')
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _index_stamp(path):
    try:
        if Path(str(path) + '-journal').exists():
            return None
        database = _stamp(path)
        try:
            wal = _stamp(Path(str(path) + '-wal'))
        except FileNotFoundError:
            wal = None
        return str(path), database, wal
    except (OSError, ValueError):
        return None


def _transition_match(transitions, old, new, checksum, path, reference):
    """Follow a unique chain for this source, anchored to the live file.

    Writers pass an inode index shared by the whole inventory. Keep support
    for the ordinary list of verified hops used by individual callers.
    """
    if not transitions or old[:4] != new[:4]:
        return False
    records = (transitions.get(old[:2], ()) if isinstance(transitions, dict) else transitions)
    try:
        guard = path.lstat()
        mode = stat.S_IMODE(guard.st_mode)
        cursor, links = old, None
        for _ in range(64):
            matches = [r for r in records if tuple(r['old']['stamp']) == cursor]
            if len(matches) != 1:
                return False
            record = matches[0]
            before, after = record['old'], record['new']
            cursor = tuple(after['stamp'])
            if (record['source'] != reference or record['sha256'] != checksum
                    or cursor[:4] != old[:4] or len(cursor) != 5
                    or before['mode'] != mode or after['mode'] != mode
                    or (links is not None and before['nlink'] != links)
                    or type(before['nlink']) is not int or type(after['nlink']) is not int
                    or min(before['nlink'], after['nlink']) < 1
                    or not (after['nlink'] == before['nlink'] + 1 or after['nlink'] < before['nlink'])):
                return False
            links = after['nlink']
            if cursor == new:
                return links == guard.st_nlink and _stamp(path) == new
    except (KeyError, TypeError, OSError, ValueError):
        return False
    return False


def _manifest_stamps(root, files, previous, transitions=None):
    """Bind original bytes once, then recheck every member and its path on reuse."""
    directories = set()
    stamps = []
    for i, (reference, checksum) in enumerate(files):
        path = root / reference
        if Path(reference).is_absolute() or '..' in path.parts:
            return None
        parent = path.parent
        while parent != root and parent not in directories:
            if not stat.S_ISDIR(parent.lstat().st_mode):
                return None
            directories.add(parent)
            parent = parent.parent
        stamp = _stamp(path)
        if previous is None:
            with path.open('rb') as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != checksum or _stamp(path) != stamp:
                    return None
        elif stamp != previous[i]:
            # A ctime-only drift is acceptable solely when a writer-verified
            # transition for this exact file and digest explains it; anything
            # else keeps the original full-rehash rejection.
            if not _transition_match(transitions, previous[i], stamp, checksum, path, reference):
                return None
        stamps.append(stamp)
    return tuple(stamps)


def evidence_manifest(repository, snapshot_ids, *, observation_ids=(), verified_transitions=None):
    if not isinstance(snapshot_ids, (list, tuple)) or len(snapshot_ids) > 1000:
        raise ValueError('快照清单必须为最多1000项的列表或元组')
    if any(not isinstance(value, str) or len(value) != 64
           or any(c not in '0123456789abcdef' for c in value) for value in snapshot_ids):
        raise ValueError('快照ID无效')
    if not isinstance(observation_ids, (list, tuple)) or len(observation_ids) > 100000:
        raise ValueError('观测清单必须为最多100000项的列表或元组')
    if any(not isinstance(value, str) or len(value) != 64
           or any(c not in '0123456789abcdef' for c in value) for value in observation_ids):
        raise ValueError('观测ID无效')
    identities = sorted(set(snapshot_ids))
    # Per-repository, bounded reuse only for recurring small manifests. The
    # first reuse checks SHA-256 for every original, including descendant blobs.
    cache = getattr(repository, '_verified_manifests', None)
    if cache is None:
        cache = repository._verified_manifests = {}
    key = (tuple(identities), tuple(sorted(set(observation_ids)))) if len(observation_ids) <= 16384 else None
    initial = _index_stamp(repository.path) if key is not None else None
    saved = cache.get(key)
    if initial is not None and saved and saved[0] == initial:
        _, payload, members, previous = saved
        try:
            stamps = _manifest_stamps(repository.root, members, previous, verified_transitions)
        except (OSError, ValueError):
            stamps = None
        if stamps is not None and _index_stamp(repository.path) == initial:
            cache[key] = initial, payload, members, stamps
            return json.loads(payload)
    cache.pop(key, None)
    files, observations = {}, set()
    # Cross-call memory of already byte-verified source objects. Batch keys drift
    # between backup revisions, so reuse is keyed per object identity, not per
    # manifest batch. A hit rechecks the exact stamp; a ctime-only drift needs a
    # writer-verified transition for this file and digest. Any miss re-verifies.
    memo = getattr(repository, '_verified_sources', None)
    if memo is None:
        memo = repository._verified_sources = _SourceMemo()

    def source(reference):
        if reference in files:
            return
        path = local_path(repository.root, reference)
        if not path.is_relative_to(repository.objects):
            raise CorruptData('原件依赖不在数据对象目录')
        stamp = _stamp(path)
        mode = stat.S_IMODE(path.lstat().st_mode)
        key = (reference, tuple(stamp[:4]))
        saved = memo.get(key)
        if saved is not None:
            hit = saved['mode'] == mode and (saved['stamp'] == stamp or _transition_match(
                verified_transitions, saved['stamp'], stamp, saved['sha256'], path, reference))
            if hit:
                files[reference] = dict(saved['entry'])
                if saved['blob'] is not None:
                    add_blob(saved['blob'])
                saved['stamp'] = stamp
                for dependency in saved['dependencies']:
                    source(dependency)
                return
        raw = path.read_bytes()
        body = json.loads(raw)
        if not isinstance(body, dict) or digest(body) != path.stem or _stamp(path) != stamp:
            raise CorruptData('原件依赖摘要不符')
        entry = {'path': reference, 'sha256': hashlib.sha256(raw).hexdigest(),
                 'kind': 'source_object'}
        files[reference] = entry
        if 'disclosure_blob' in body:
            add_blob(body['disclosure_blob'])
        dependencies = body.get('dependencies', [])
        if not isinstance(dependencies, list) or any(not isinstance(d, str) for d in dependencies):
            raise CorruptData('原件依赖列表不合法')
        memo.put(key, {'stamp': stamp, 'mode': mode, 'sha256': entry['sha256'],
                       'entry': dict(entry), 'blob': body.get('disclosure_blob'),
                       'dependencies': dependencies})
        for dependency in dependencies:
            source(dependency)

    def add_blob(blob):
        # The parent's immutable JSON cannot prove its separate PDF is intact.
        from china_stock_sim.common.evidence_objects import verify

        verify(repository.root, blob, max_bytes=6 * 1024 * 1024)
        info = blob['_evidence_ref']
        files[info['path']] = {'path': info['path'], 'sha256': info['stored_sha256'],
                               'kind': 'source_object'}

    # Snapshot IDs already bind the entire envelope body, including its ordered
    # members. Verify every distinct observation (and its raw dependencies) once.
    snapshot_hashes = {}
    for identity in identities:
        reference = f'data/normalized/snapshots/{identity}.json'
        try:
            raw = local_path(repository.root, reference).read_bytes()
            envelope = json.loads(raw)
        except (OSError, ValueError) as exc:
            raise CorruptData('快照文件缺失或损坏') from exc
        if envelope.get('snapshot_id') != identity or digest(envelope.get('body')) != identity:
            raise CorruptData('快照摘要不符')
        observations.update(envelope['body']['observation_ids'])
        snapshot_hashes[reference] = hashlib.sha256(raw).hexdigest()
    observations.update(observation_ids)
    members = sorted(observations)
    for i in range(0, len(members), 512):
        for row in repository.by_ids(members[i:i+512]):
            source(row['raw_ref'])
    for reference, checksum in snapshot_hashes.items():
        if hashlib.sha256(local_path(repository.root, reference).read_bytes()).hexdigest() != checksum:
            raise CorruptData('导出期间快照发生变化')
        files[reference] = {'path': reference, 'sha256': checksum, 'kind': 'market_snapshot'}
    result = {'state': 'READY', 'snapshot_ids': identities,
            'observation_ids': sorted(observations), 'files': [files[p] for p in sorted(files)],
            'index_required': {'path': 'data/state/market.sqlite3',
                               'observation_ids': sorted(observations)},
            'read_only': True}
    if initial is not None and len(files) <= 4096 and len(observations) <= 16384 and _index_stamp(repository.path) == initial:
        payload = json.dumps(result, ensure_ascii=False, separators=(',', ':'))
        if len(payload) <= 3_000_000:
            members = tuple((f['path'], f['sha256']) for f in result['files'])
            if len(cache) >= 8:
                cache.pop(next(iter(cache), None), None)
            cache[key] = initial, payload, members, None
    return result
