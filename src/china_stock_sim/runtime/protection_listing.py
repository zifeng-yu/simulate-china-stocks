"""Persist directory membership while spending at most one slice's file inspections.

Directory names are read once per changed directory. Each child is lstat'ed before admission.
A final check of all directory generations detects additions, removals, or renames made
after enumeration. File contents and identities are checked by the protection inventory.
"""
import os
import stat
from pathlib import Path

from china_stock_sim.common import audit_archive

from .recording import owned

ROOTS = ("logs", "docs", audit_archive.DIRECTORY)


def _stamp(root, relative):
    path = owned(root, relative)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("PROTECTION_UNSAFE_SOURCE")
    return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]


def _eligible(directory, name):
    if directory == "logs":
        return name.endswith(".json") and name != "project-current-state.json"
    if directory == audit_archive.DIRECTORY:
        return name.endswith(".evidence")
    return True


def current(root, listing):
    return all(row["stamp"] == _stamp(root, name) for name, row in listing.items())


def advance(root, listing, limit):
    """Mutate the protected cache's listing. Return names when complete plus work counters."""
    visited = set()
    queue = list(ROOTS)
    inspected = 0
    changed = False
    pending = []
    while queue:
        directory = queue.pop()
        if directory in visited:
            continue
        visited.add(directory)
        stamp = _stamp(root, directory)
        row = listing.get(directory)
        if row is None or row["stamp"] != stamp:
            names = [] if stamp is None else sorted(n for n in os.listdir(owned(root, directory)) if _eligible(directory, n))
            if _stamp(root, directory) != stamp:
                raise ValueError("PROTECTION_SOURCE_CHANGED")
            row = listing[directory] = {"stamp": stamp, "remaining": names, "index": 0, "files": [], "subdirs": []}
            changed = True
        if "remaining" in row:
            entries = row["remaining"]
            stop = min(len(entries), row["index"] + max(0, limit - inspected))
            for name in entries[row["index"]:stop]:
                relative = str(Path(directory) / name)
                info = owned(root, relative).lstat()
                if stat.S_ISLNK(info.st_mode):
                    raise ValueError("PROTECTION_UNSAFE_SOURCE")
                if stat.S_ISREG(info.st_mode):
                    row["files"].append(relative)
                elif stat.S_ISDIR(info.st_mode) and (directory == "docs" or directory.startswith("docs/")):
                    row["subdirs"].append(relative)
                inspected += 1
                changed = True
            row["index"] = stop
            if stop < len(entries):
                pending.append(directory)
            else:
                del row["remaining"], row["index"]
                changed = True
        queue.extend(row["subdirs"])
    for removed in set(listing) - visited:
        del listing[removed]
        changed = True
    if not current(root, listing):
        raise ValueError("PROTECTION_SOURCE_CHANGED")
    names = None if pending else sorted(name for row in listing.values() for name in row["files"])
    return names, {"changed": changed, "entries_checked": inspected, "pending_directories": len(pending)}
