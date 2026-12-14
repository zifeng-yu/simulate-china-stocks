"""Content-addressed pages for large creation/verification cursors. Caller holds the writer lock."""

import fcntl
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager

from . import backup_proofs

FORMAT = "BACKUP_PROGRESS_SEGMENTS_1"
PAGE_BYTES = 512 * 1024
MAX_LOGICAL_BYTES = 256 * 1024 * 1024
MAX_PAGES = 16384
HEX = re.compile("[0-9a-f]{64}\\Z")


def encoded(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        default=lambda v: sorted(v) if isinstance(v, set) else v,
    ).encode()


def signature(raw):
    return hashlib.sha256(raw).hexdigest()


def directory(path):
    folder = path.parent / (path.stem + ".parts")
    if not HEX.fullmatch(path.stem) or folder.is_symlink():
        raise ValueError("invalid checkpoint directory")
    return folder


def sync_folder(folder):
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@contextmanager
def locked(folder, *, exclusive):
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def save(path, progress, parent_digest, pages=None, *, writes=None):
    folder = directory(path)
    folder.mkdir(exist_ok=True)
    pages = {} if pages is None else pages
    sum_bytes = [0]

    def put(raw):
        if len(raw) > PAGE_BYTES:
            raise ValueError("checkpoint page exceeds bound")
        key = signature(raw)
        if key not in pages:
            if len(pages) >= MAX_PAGES or sum_bytes[0] + len(raw) > MAX_LOGICAL_BYTES:
                raise ValueError("too many checkpoint pages")
            dest = folder / (key + ".json")
            if dest.exists() or dest.is_symlink():
                if dest.is_symlink() or not stat.S_ISREG(dest.lstat().st_mode):
                    raise ValueError("invalid checkpoint page type")
                if backup_proofs._read(dest, PAGE_BYTES) != raw:
                    # These bytes were regenerated under the archive and writer
                    # guards. Repair only the disposable content-addressed page.
                    backup_proofs._write(dest, raw)
                    if writes is not None:
                        writes[key] = len(raw)
            else:
                backup_proofs._write(dest, raw)
                if writes is not None:
                    writes[key] = len(raw)
            pages[key] = len(raw)
            sum_bytes[0] += len(raw)
        return key

    def node(value, level=0):
        if level > 40:
            raise ValueError("checkpoint depth")
        if isinstance(value, set):
            value = sorted(value)
        if isinstance(value, dict) and (level == 0 or len(value) > 768):
            if len(value) <= 768:
                return put(
                    encoded(
                        ["mapping", [[k, node(v, level + 1)] for k, v in sorted(value.items())]]
                    )
                )
            buckets = {}
            for k, v in value.items():
                prefix = signature(k.encode())[level % 64]
                buckets.setdefault(prefix, {})[k] = v
            return put(encoded(["union", [node(v, level + 1) for _, v in sorted(buckets.items())]]))
        if isinstance(value, (list, tuple)) and len(value) > 128:
            return put(
                encoded(
                    [
                        "pages",
                        [node(value[i : i + 128], level + 1) for i in range(0, len(value), 128)],
                    ]
                )
            )
        raw = encoded(["value", value])
        if len(raw) <= PAGE_BYTES:
            return put(raw)
        if isinstance(value, dict):
            return put(
                encoded(["mapping", [[k, node(v, level + 1)] for k, v in sorted(value.items())]])
            )
        if isinstance(value, (list, tuple)):
            return put(encoded(["items", [node(v, level + 1) for v in value]]))
        if isinstance(value, str):
            # JSON escapes can occupy six bytes per codepoint.
            step = PAGE_BYTES // 8
            return put(
                encoded(
                    [
                        "text",
                        [node(value[i : i + step], level + 1) for i in range(0, len(value), step)],
                    ]
                )
            )
        raise ValueError("indivisible checkpoint scalar exceeds bound")

    top = node(progress)
    sync_folder(folder)
    descriptor = {
        "format": FORMAT,
        "owner": path.stem,
        "top": top,
        "page_count": len(pages),
        "page_bytes": sum(pages.values()),
        "parent_sha256": parent_digest,
    }
    return encoded({"manifest": descriptor, "sha256": signature(encoded(descriptor))}) + b"\n"


def load(path, envelope, byte_budget=None, *, read_tally=None):
    with locked(directory(path), exclusive=False):
        maximum = backup_proofs.MAX_ROOT_BYTES
        if byte_budget is not None:
            maximum = min(maximum, byte_budget)
        raw = backup_proofs._read(path, maximum)
        if read_tally is not None:
            read_tally["read_bytes"] += len(raw)
        if byte_budget is not None:
            byte_budget -= len(raw)
        current = json.loads(raw)
        if current != envelope:
            raise BlockingIOError("checkpoint root changed before reading pages")
        return _expand(path, envelope, byte_budget, read_tally=read_tally)


def _expand(path, envelope, byte_budget=None, *, collect=None, read_tally=None):
    manifest = envelope["manifest"]
    folder = directory(path)
    if (
        set(envelope) != {"manifest", "sha256"}
        or not isinstance(manifest, dict)
        or set(manifest) != {"format", "owner", "top", "page_count", "page_bytes", "parent_sha256"}
        or signature(encoded(manifest)) != envelope["sha256"]
        or manifest["format"] != FORMAT
        or manifest["owner"] != path.stem
        or type(manifest["page_count"]) is not int
        or not 0 < manifest["page_count"] <= MAX_PAGES
        or type(manifest["page_bytes"]) is not int
        or not 0
        < manifest["page_bytes"]
        <= min(MAX_LOGICAL_BYTES, manifest["page_count"] * PAGE_BYTES)
        or (manifest["parent_sha256"] is not None and not HEX.fullmatch(manifest["parent_sha256"]))
        or byte_budget is not None
        and manifest["page_bytes"] > byte_budget
    ):
        raise ValueError("invalid checkpoint manifest")
    seen, consumed, nodes, expanded = {}, 0, 0, 0

    def expand(key, ancestors):
        nonlocal consumed, nodes, expanded
        nodes += 1
        if (
            not isinstance(key, str)
            or not HEX.fullmatch(key)
            or key in ancestors
            or len(ancestors) > 40
            or nodes > MAX_PAGES * 64
        ):
            raise ValueError("invalid checkpoint link")
        child = folder / (key + ".json")
        if child.is_symlink():
            raise ValueError("checkpoint page is a symlink")
        remaining = (
            min(MAX_LOGICAL_BYTES, byte_budget if byte_budget is not None else MAX_LOGICAL_BYTES)
            - expanded
        )
        if remaining <= 0 or (key in seen and seen[key] > remaining):
            raise ValueError("expanded checkpoint exceeds read budget")
        raw = backup_proofs._read(child, min(PAGE_BYTES, remaining))
        if read_tally is not None:
            read_tally["read_bytes"] += len(raw)
        if signature(raw) != key:
            raise ValueError("invalid checkpoint page")
        size = len(raw)
        if key not in seen:
            if len(seen) >= manifest["page_count"]:
                raise ValueError("too many linked checkpoint pages")
            consumed += size
            if consumed > manifest["page_bytes"]:
                raise ValueError("invalid checkpoint page count")
            seen[key] = size
        # Decode one page at a time: no second fully materialized dictionary of
        # parsed leaf data, and equal subtrees return independent mutable values.
        kind, items = json.loads(raw)
        expanded += size
        if expanded > MAX_LOGICAL_BYTES:
            raise ValueError("expanded checkpoint exceeds bound")
        following = ancestors | {key}
        if collect is not None:
            collect.add(key)
            if kind in {"pages", "union", "text", "items", "mapping"}:
                for child in items:
                    expand(child[1] if kind == "mapping" else child, following)
            elif kind != "value":
                raise ValueError("unknown checkpoint node")
            return None
        if kind == "value":
            return items
        if not isinstance(items, list):
            raise ValueError("invalid checkpoint node")
        if kind == "mapping":
            result = {}
            for name, ident in items:
                if type(name) is not str or name in result:
                    raise ValueError("duplicate checkpoint key")
                result[name] = expand(ident, following)
            return result
        if kind == "union":
            result = {}
            for item in items:
                page = expand(item, following)
                if not isinstance(page, dict) or not result.keys().isdisjoint(page):
                    raise ValueError("overlapping checkpoint pages")
                result.update(page)
            return result
        if kind == "pages":
            result = []
            for item in items:
                page = expand(item, following)
                if not isinstance(page, list):
                    raise ValueError("invalid sequence page")
                result.extend(page)
            return result
        if kind == "text":
            parts = [expand(item, following) for item in items]
            if not all(isinstance(part, str) for part in parts):
                raise ValueError("invalid text page")
            return "".join(parts)
        if kind == "items":
            return [expand(item, following) for item in items]
        raise ValueError("unknown checkpoint node")

    result = expand(manifest["top"], set())
    if len(seen) != manifest["page_count"] or consumed != manifest["page_bytes"]:
        raise ValueError("incomplete checkpoint")
    return result


def sweep(path, keep, previous, limit=64, *, meter=None, byte_budget=None):
    """Under the directory's exclusive lock, collect closed-unreachable content pages."""
    if previous is not None:
        _expand(path, previous, collect=keep)
    folder = directory(path)
    removed = checked = 0
    with os.scandir(folder) as entries:
        for entry in entries:
            key, suffix = os.path.splitext(entry.name)
            if suffix != ".json" or not HEX.fullmatch(key) or key in keep:
                continue
            if not entry.is_file(follow_symlinks=False):
                continue
            candidate = folder / entry.name
            value = candidate.lstat()
            if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1 or value.st_size > PAGE_BYTES:
                continue
            # A filename alone does not authorize deletion of foreign bytes.
            if byte_budget is not None and value.st_size > byte_budget:
                break
            if checked >= limit:
                break
            checked += 1
            raw = backup_proofs._read(candidate, min(PAGE_BYTES, value.st_size))
            if meter is not None:
                meter["read_bytes"] += len(raw)
            if byte_budget is not None:
                byte_budget -= len(raw)
            if signature(raw) != key:
                continue
            candidate.unlink()
            removed += 1
            if removed >= limit:
                break
    return removed


def cleanup_retired(path, limit=64, *, meter=None, byte_budget=None):
    folder = directory(path)
    marker = folder / "retired"
    if not folder.is_dir() or not marker.is_file() or marker.is_symlink():
        return 0
    with locked(folder, exclusive=True):
        if (
            path.exists()
            or (folder / "writing").exists()
            or (byte_budget is not None and byte_budget < 66)
        ):
            return 0
        content = backup_proofs._read(marker, 66)
        if meter is not None:
            meter["read_bytes"] += len(content)
        if content != path.stem.encode():
            return 0
        if byte_budget is not None:
            byte_budget -= len(content)
        return sweep(path, set(), None, limit, meter=meter, byte_budget=byte_budget)


def retire(path, before_remove=lambda: None, *, collect_pages=True):
    """Release the authoritative cursor and only its checked, content-addressed pages."""
    folder = directory(path)
    if not folder.exists():
        before_remove()
        path.unlink(missing_ok=True)
        return
    with locked(folder, exclusive=True):
        before_remove()
        path.unlink(missing_ok=True)
        (folder / "writing").unlink(missing_ok=True)
        backup_proofs._write(folder / "retired", path.stem.encode())
        previous = folder / "previous.json"
        if previous.is_file() and not previous.is_symlink():
            previous.unlink()
        if collect_pages:
            sweep(path, set(), None)
