"""Derived journal of writer-verified link transitions; rebuildable, never trust alone.

Entries only record file-identity moves that a backup writer already byte-verified
(hashed source bytes, checked the exact post-link stat, permitted nlink delta).
Consumers re-anchor the final hop against the live source and reject any mismatch;
a missing, damaged or stale journal only loses optimization, never correctness.

The journal is derived state under data/state/verification/link-journal/. It is
not part of any backup, manifest or recovery point, and deleting it merely forces
the ordinary cold verification path. Appends happen only under the ledger writer
lock; readers use stamp-guarded reads and fall back to cold on any concurrent
change.
"""

import json
import os
import re
import tempfile

from china_stock_sim.ledger.backup_links import owned_regular

RELATIVE = 'data/state/verification/link-journal/journal.jsonl'
MAX_BYTES = 32 * 1024 * 1024
_HASH = re.compile(r'[0-9a-f]{64}\Z')


def _valid_record(record):
    try:
        old, new = record['old'], record['new']
        return (isinstance(record.get('source'), str)
                and isinstance(record.get('sha256'), str)
                and _HASH.fullmatch(record['sha256']) is not None
                and isinstance(old, dict) and isinstance(new, dict)
                and isinstance(old.get('stamp'), list) and len(old['stamp']) == 5
                and isinstance(new.get('stamp'), list) and len(new['stamp']) == 5
                and all(type(part) is int for part in old['stamp'] + new['stamp'])
                and old['stamp'][:4] == new['stamp'][:4]
                and type(old['mode']) is int and type(new['mode']) is int
                and old['mode'] == new['mode']
                and type(old['nlink']) is int and type(new['nlink']) is int
                and old['nlink'] > 0 and new['nlink'] > 0
                # A writer adds one link or removes a group at retention.
                and (new['nlink'] == old['nlink'] + 1 or new['nlink'] < old['nlink']))
    except (KeyError, TypeError, ValueError):
        return False


def _hops(batch):
    records = []
    for key, record in batch.records.items():
        if key in batch.invalid:
            continue
        verified = record.get('verified') or []
        for before, after in zip(verified, verified[1:]):
            hop = {'source': record['source'], 'old': before, 'new': after,
                   'sha256': record['sha256']}
            if _valid_record(hop):
                records.append(hop)
    return records


def _atomic_write(path, raw):
    descriptor, temporary = tempfile.mkstemp(prefix='.link-journal-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def append(root, batch):
    """Persist this writer's verified transitions; call only under the ledger writer lock."""
    hops = _hops(batch)
    if not hops:
        return 0
    path = owned_regular(root, RELATIVE)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = b''.join((json.dumps(hop, ensure_ascii=False, separators=(',', ':')) + '\n').encode()
                    for hop in hops)
    try:
        current = path.stat().st_size if path.exists() else 0
        if current + len(data) > MAX_BYTES:
            # Keep the newest tail within half the budget; older hops only lose
            # optimization. Stamp-guard the rewrite against a concurrent writer.
            before = path.lstat() if path.exists() else None
            raw = path.read_bytes() if path.exists() else b''
            if before is not None:
                after = path.lstat()
                if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                        after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                    return 0
            keep, total = [], 0
            for line in reversed(raw.splitlines(keepends=True)):
                if total + len(line) > MAX_BYTES // 2:
                    break
                keep.append(line)
                total += len(line)
            _atomic_write(path, b''.join(reversed(keep)))
        with open(path, 'ab') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        return len(hops)
    except OSError:
        return 0


def stamp(root):
    """Cheap identity of the journal for scope-level caching; None when absent."""
    try:
        info = owned_regular(root, RELATIVE).lstat()
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    except (OSError, ValueError):
        return None


def load(root):
    """Read all validated hops; any concurrent change or damage yields a cold fallback."""
    try:
        path = owned_regular(root, RELATIVE)
        if not path.is_file():
            return []
        before = path.lstat()
        raw = path.read_bytes()
        after = path.lstat()
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            return []
        records = []
        for line in raw.splitlines():
            try:
                record = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if _valid_record(record):
                records.append(record)
        return records
    except (OSError, ValueError):
        return []
