"""Bounded, disposable proofs of a fully verified backup's physical closure.

The root is published last. Segment names are stable, so rebinding filesystem
identities does not create an ever-growing history of derived cache files.
"""

import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path, PurePosixPath

from china_stock_sim.ledger.backup_links import identity as link_identity
from china_stock_sim.ledger.backup_links import owned_regular
from china_stock_sim.ledger.kernel import digest

KIND = 'backup_archive_layout_v2'
FORMAT = 'backup_segments_v1'
MAX_ROOT_BYTES = 256 * 1024
MAX_SEGMENT_BYTES = 256 * 1024
MAX_SEGMENT_ITEMS = 256
MAX_DEPENDENCIES = 100000
MAX_SEGMENTS = 1024
MAX_CLEANUP_ROOTS = 64
MAX_CLEANUP_BYTES = 8 * 1024 * 1024
_HASH = re.compile('[0-9a-f]{64}')


class ProofLimit(ValueError):
    """A cache resource limit, never an integrity or financial failure."""


class DependencyChanged(ValueError):
    """A verified physical guard changed before final publication."""


class ProofWriteError(OSError):
    """A cache publication failed after a valid verification/rebinding."""


def _encoded(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True,
                       separators=(',', ':')) + '\n').encode()


def _archive_id(relative):
    path = PurePosixPath(relative)
    if (path.as_posix() != relative or '..' in path.parts or len(path.parts) < 5
            or path.parts[:3] != ('data', 'backups', 'ledger')
            or path.parts[3] in {'.', '..'}):
        raise ValueError('备份证明成员不属于独立归档')
    return path.parts[3]


def _directory(root, identity):
    if not isinstance(identity, str) or not _HASH.fullmatch(identity):
        raise ValueError('备份证明身份无效')
    return owned_regular(root, 'data/state/verification/backup-segments/' + identity)


def _segment_path(root, identity, index):
    if type(index) is not int or not 0 <= index < MAX_SEGMENTS:
        raise ValueError('备份证明分段编号无效')
    return _directory(root, identity) / (str(index) + '.json')


def _read(path, limit):
    """Bound encoded allocation and reject symlinks or a changing cache file."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, 'rb') as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
            raise ValueError('备份证明分段不是有界普通文件')
        raw = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
    def guard(value):
        return (value.st_dev, value.st_ino, value.st_mode, value.st_size,
                value.st_mtime_ns, value.st_ctime_ns, value.st_nlink)
    if (len(raw) > limit or guard(before) != guard(after) or guard(path.lstat()) != guard(after)):
        raise ValueError('备份证明分段读取期间变化')
    return raw


def _write(path, raw):
    """Atomic cache publication; callers separately check the owned parent chain."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # mkdir(exist_ok=True) must not turn an existing symlink into a trusted parent.
    for parent in (path.parent, *path.parent.parents):
        if parent.is_symlink():
            raise ValueError('备份证明目录不可含符号链接')
    if path.is_symlink():
        raise ValueError('备份证明分段不可为符号链接')
    descriptor, temporary = tempfile.mkstemp(prefix='.segment-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _item(value):
    if not isinstance(value, dict):
        raise ValueError('备份证明依赖无效')
    path, checksum, stamp = value.get('path'), value.get('sha256'), value.get('file_identity')
    if (not isinstance(path, str) or not path or len(path.encode()) > 16384
            or not isinstance(checksum, str) or not _HASH.fullmatch(checksum)
            or not isinstance(stamp, list) or len(stamp) != 5
            or any(type(part) is not int or part < 0 for part in stamp)):
        raise ValueError('备份证明依赖字段无效')
    # Backup validation consumes only the physical closure; no large document
    # bodies or semantic details belong in this representation.
    return {'path': path, 'sha256': checksum, 'file_identity': list(stamp),
            'kind': 'backup_archive_file'}


def _root(proof):
    if (not isinstance(proof, dict) or proof.get('format') != FORMAT
            or proof.get('kind') != KIND or proof.get('state') != 'VERIFIED'
            or not isinstance(proof.get('identity'), str)
            or not _HASH.fullmatch(proof['identity'])
            or not isinstance(proof.get('validator'), str)
            or not _HASH.fullmatch(proof['validator'])
            or not isinstance(proof.get('archive_id'), str)
            or _archive_id('data/backups/ledger/' + proof['archive_id'] + '/member') != proof['archive_id']):
        raise ValueError('备份证明根无效')
    count, segments = proof.get('dependency_count'), proof.get('segments')
    if (type(count) is not int or not 0 < count <= MAX_DEPENDENCIES
            or not isinstance(segments, list) or not segments or len(segments) > MAX_SEGMENTS
            or len(_encoded({'verification': proof, 'sha256': digest(proof)})) > MAX_ROOT_BYTES):
        raise ProofLimit('备份证明根超限')
    total = 0
    for index, segment in enumerate(segments):
        if (not isinstance(segment, dict) or segment.get('index') != index
                or type(segment.get('index')) is not int
                or type(segment.get('count')) is not int
                or not 1 <= segment['count'] <= MAX_SEGMENT_ITEMS
                or type(segment.get('bytes')) is not int
                or not 0 < segment['bytes'] <= MAX_SEGMENT_BYTES
                or not isinstance(segment.get('sha256'), str)
                or not _HASH.fullmatch(segment['sha256'])):
            raise ValueError('备份证明分段集合无效')
        total += segment['count']
    if total != count:
        raise ValueError('备份证明成员总数不符')
    return segments


def _read_segment(root, proof, segment, *, consume=None, metric=None):
    if consume is not None and not consume(segment['bytes']):
        raise ProofLimit('备份证明重绑定读取预算耗尽')
    path = _segment_path(root, proof['identity'], segment['index'])
    raw = _read(path, MAX_SEGMENT_BYTES)
    if metric:
        metric('backup_proof_segments_read')
        metric('backup_proof_bytes_read', len(raw))
    if len(raw) != segment['bytes'] or hashlib.sha256(raw).hexdigest() != segment['sha256']:
        raise ValueError('备份证明分段摘要不符')
    value = json.loads(raw)
    if (not isinstance(value, dict) or value.get('format') != FORMAT
            or value.get('identity') != proof['identity']
            or value.get('validator') != proof['validator']
            or type(value.get('index')) is not int
            or value.get('index') != segment['index']
            or not isinstance(value.get('dependencies'), list)
            or len(value['dependencies']) != segment['count']):
        raise ValueError('备份证明分段身份或成员数不符')
    files = [_item(item) for item in value['dependencies']]
    if any(_archive_id(item['path']) != proof['archive_id'] for item in files):
        raise ValueError('备份证明分段包含另一归档成员')
    return files


def current(root, proof, *, metric=None):
    """Check all members; a root alone can never authorize a hot verification."""
    seen = set()
    try:
        for segment in _root(proof):
            for item in _read_segment(root, proof, segment, metric=metric):
                if item['path'] in seen:
                    raise ValueError('备份证明成员重复')
                seen.add(item['path'])
                if link_identity(owned_regular(root, item['path']))['stamp'] != item['file_identity']:
                    return False
                if metric:
                    metric('backup_proof_dependencies_checked')
        return len(seen) == proof['dependency_count']
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return False


def _publish_segment(root, proof, index, dependencies, metric):
    body = {'format': FORMAT, 'identity': proof['identity'], 'validator': proof['validator'],
            'index': index, 'dependencies': dependencies}
    raw = _encoded(body)
    if len(raw) > MAX_SEGMENT_BYTES:
        raise ProofLimit('备份证明分段字节超限')
    try:
        _write(_segment_path(root, proof['identity'], index), raw)
    except (OSError, ValueError) as exc:
        raise ProofWriteError('备份证明分段写入失败') from exc
    if metric:
        metric('backup_proof_segments_written')
        metric('backup_proof_bytes_written', len(raw))
    return {'index': index, 'count': len(dependencies), 'bytes': len(raw),
            'sha256': hashlib.sha256(raw).hexdigest()}


def _file_guard(path):
    value = path.lstat()
    if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
        raise ValueError('派生证明清理只允许非共享普通文件')
    return (value.st_dev, value.st_ino, value.st_mode, value.st_size,
            value.st_mtime_ns, value.st_ctime_ns, value.st_nlink)


def _directory_guard(path):
    value = path.lstat()
    if not stat.S_ISDIR(value.st_mode):
        raise ValueError('派生证明清理目录类型无效')
    return value.st_dev, value.st_ino, value.st_mode


def _absent(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def cleanup_superseded(root, current_proof, *, metric=None):
    """Bounded cleanup of this format only, after a complete replacement exists.

Every deletion is pre-inventoried. Unknown files, aliases and symlinks hold the
whole candidate; backup directories and ordinary flat receipts are never swept.
"""
    consumed = 0

    def consume(size):
        nonlocal consumed
        if consumed + size > MAX_CLEANUP_BYTES:
            raise ProofLimit('派生备份证明清理预算耗尽')
        consumed += size
        return True

    try:
        for key in candidate_keys(root, limit=MAX_CLEANUP_ROOTS):
            if key == current_proof['identity']:
                continue
            try:
                root_path = owned_regular(root, 'data/state/verification/' + key + '.json')
                root_guard = _file_guard(root_path)
                consume(root_guard[3])
                raw = _read(root_path, MAX_ROOT_BYTES)
                envelope = json.loads(raw)
                proof = envelope['verification']
                if (envelope.get('sha256') != digest(proof) or proof.get('identity') != key
                        or key != digest({'root': str(Path(root).resolve()), 'kind': KIND,
                            'content_hash': proof.get('content_hash'), 'validator': proof.get('validator')})):
                    raise ValueError('派生备份证明清理根身份无效')
                _root(proof)
                archive = owned_regular(root, 'data/backups/ledger/' + proof['archive_id'])
                reason = ('retired_archives' if _absent(archive) else
                          'replaced_validators' if proof['archive_id'] == current_proof['archive_id']
                          and proof.get('content_hash') == current_proof.get('content_hash')
                          and proof['validator'] != current_proof['validator'] else None)
                if reason is None:
                    continue
                folder = _directory(root, key)
                folder_guard = _directory_guard(folder)
                expected = {str(part['index']) + '.json' for part in proof['segments']}
                with os.scandir(folder) as entries:
                    names = set()
                    for entry in entries:
                        if (entry.name not in expected or entry.name in names
                                or not entry.is_file(follow_symlinks=False)):
                            raise ValueError('派生备份证明含未知文件，保留')
                        names.add(entry.name)
                if names != expected:
                    raise ValueError('派生备份证明分段集合缺损，保留')
                targets, seen = [], set()
                for segment in proof['segments']:
                    path = _segment_path(root, key, segment['index'])
                    guard = _file_guard(path)
                    for item in _read_segment(root, proof, segment, consume=consume):
                        if item['path'] in seen:
                            raise ValueError('派生备份证明清理成员重复')
                        seen.add(item['path'])
                    targets.append((path, guard))
                if len(seen) != proof['dependency_count'] or _file_guard(root_path) != root_guard:
                    raise ValueError('派生备份证明清理前集合或根变化')
                targets.append((root_path, root_guard))
                published_path = owned_regular(root,
                    'data/state/verification/' + current_proof['identity'] + '.json')
                published = json.loads(_read(published_path, MAX_ROOT_BYTES))
                published_body = published['verification']
                if (published.get('sha256') != digest(published_body)
                        or any(published_body.get(name) != value for name, value in current_proof.items())):
                    raise ValueError('新的完整备份证明已变化，保留旧证明')
                if reason == 'retired_archives' and not _absent(owned_regular(root,
                        'data/backups/ledger/' + proof['archive_id'])):
                    raise ValueError('已删除归档目录重新出现，保留证明')
                for path, guard in targets:
                    owned_regular(root, str(path.relative_to(root)))
                    if (reason == 'retired_archives' and not _absent(owned_regular(root,
                            'data/backups/ledger/' + proof['archive_id']))):
                        raise ValueError('归档在清理期间重新出现')
                    if _directory_guard(folder) != folder_guard or _file_guard(path) != guard:
                        raise ValueError('派生备份证明清理期间变化')
                    path.unlink()
                    if metric:
                        metric('backup_proof_cleanup_files')
                        metric('backup_proof_cleanup_bytes', guard[3])
                if _directory_guard(folder) != folder_guard:
                    raise ValueError('派生备份证明清理目录变化')
                folder.rmdir()  # Fails closed if a new or unknown file appeared.
                if metric:
                    metric('backup_proof_cleanup_' + reason)
            except ProofLimit:
                raise
            except (OSError, ValueError, TypeError, KeyError, RecursionError):
                if metric:
                    metric('backup_proof_cleanup_holds')
    except ProofLimit:
        if metric:
            metric('backup_proof_cleanup_budget_exhausted')
    except (OSError, ValueError):
        if metric:
            metric('backup_proof_cleanup_holds')


def remember(root, header, files, *, save_root, metric=None):
    """Publish segments and finally the root, with bounded transient memory.

save_root=None is the ordinary read-only path: it checks already verified
guards but never creates cache files or retains a large in-memory proof.
"""
    proof = {**header, 'format': FORMAT, 'dependency_count': 0, 'segments': []}
    seen, pending, pending_bytes = set(), [], 0
    try:
        for original in files:
            item = _item(original)
            archive = _archive_id(item['path'])
            if 'archive_id' not in proof:
                proof['archive_id'] = archive
            elif proof['archive_id'] != archive:
                raise ValueError('备份证明依赖混入另一归档')
            try:
                if link_identity(owned_regular(root, item['path']))['stamp'] != item['file_identity']:
                    raise ValueError('changed')
            except (ValueError, OSError):
                # This is a changed dependency, not a disposable cache failure.
                raise DependencyChanged('备份文件在核验后发生变化') from None
            if item['path'] in seen:
                raise ValueError('备份证明成员重复')
            seen.add(item['path'])
            if len(seen) > MAX_DEPENDENCIES:
                raise ProofLimit('备份证明成员总数超限')
            if save_root is None:
                continue
            # Count each encoded item once, reserving bounded envelope overhead.
            item_bytes = len(_encoded(item))
            if pending and pending_bytes + item_bytes + 512 > MAX_SEGMENT_BYTES:
                proof['segments'].append(_publish_segment(root, proof, len(proof['segments']), pending, metric))
                pending, pending_bytes = [], 0
            pending.append(item)
            pending_bytes += item_bytes
            if len(pending) == MAX_SEGMENT_ITEMS:
                proof['segments'].append(_publish_segment(root, proof, len(proof['segments']), pending, metric))
                pending, pending_bytes = [], 0
            if len(proof['segments']) >= MAX_SEGMENTS and pending:
                raise ProofLimit('备份证明分段数超限')
        if save_root is None:
            return None
        if pending:
            proof['segments'].append(_publish_segment(root, proof, len(proof['segments']), pending, metric))
        proof['dependency_count'] = len(seen)
        _root(proof)
        if not save_root(proof):
            if metric:
                metric('backup_proof_write_failures')
            return None
        cleanup_superseded(root, proof, metric=metric)
        return proof
    except DependencyChanged:
        raise
    except ProofLimit:
        if metric:
            metric('backup_proof_scale_rejections')
        return None
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        if metric:
            metric('backup_proof_write_failures')
        return None


def candidate_keys(root, *, limit=1024):
    """Find backup roots directly instead of scanning unrelated document proofs."""
    directory = owned_regular(root, 'data/state/verification/backup-segments')
    if not directory.is_dir():
        return
    count = 0
    with os.scandir(directory) as entries:
        for entry in entries:
            if count >= limit:
                return
            count += 1
            if _HASH.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False):
                yield entry.name


def rebind(root, proof, approved, *, save_root, consume, metric=None):
    """Rebind only exact link transitions already verified by the backup writer."""
    segments, seen, changed = [], set(), False
    for segment in _root(proof):
        files = _read_segment(root, proof, segment, consume=consume, metric=metric)
        segment_changed = False
        for item in files:
            if item['path'] in seen:
                raise ValueError('备份证明成员重复')
            seen.add(item['path'])
            current_identity = link_identity(owned_regular(root, item['path']))
            if current_identity['stamp'] == item['file_identity']:
                continue
            transition = approved.get(tuple(item['file_identity']))
            if (transition is None or current_identity != transition['new']
                    or item['sha256'] != transition['sha256']):
                raise ValueError('备份证明存在未经授权的文件身份变化')
            item['file_identity'] = current_identity['stamp']
            changed = segment_changed = True
        segments.append(_publish_segment(root, proof, segment['index'], files, metric)
                        if segment_changed else segment)
    if len(seen) != proof['dependency_count']:
        raise ValueError('备份证明重绑定成员集合不完整')
    if not changed:
        return None
    replacement = {**proof, 'segments': segments}
    _root(replacement)
    return replacement if save_root(replacement) else False
