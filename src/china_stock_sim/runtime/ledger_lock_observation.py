"""One bounded lock observation from a separate process. The transaction never opens another DB descriptor."""

import ctypes
import fcntl
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

_RANGES = {"shared": (0x40000002, 510), "reserved": (0x40000001, 1), "pending": (0x40000000, 1)}
_STATES = {"OBSERVED", "NO_LOCK_SEEN", "UNSUPPORTED", "UNAVAILABLE", "TIMEOUT", "BUDGET_EXHAUSTED"}
_ROLES = {"THIS_WRITER", "WORKFLOW", "HOMEPAGE", "UPLOAD", "NATIVE_READER", "UNKNOWN"}


def safe_observation(value):
    """Both the raw writer and history reader accept exactly these identifiers and enums."""
    if (
        not isinstance(value, dict)
        or type(value.get("state")) is not str
        or value["state"] not in _STATES
    ):
        return {}
    if value["state"] != "OBSERVED":
        return {"state": value["state"]}
    result = {"state": "OBSERVED"}
    for name in _RANGES:
        row = value.get(name)
        if row is None:
            continue
        if (
            not isinstance(row, dict)
            or type(row.get("pid")) is not int
            or not 0 < row["pid"] <= 2**31 - 1
            or row.get("mode") not in ("READ", "WRITE")
            or type(row.get("role")) is not str
            or row["role"] not in _ROLES
        ):
            return {}
        result[name] = {k: row[k] for k in ("pid", "mode", "role")}
    return result if len(result) > 1 else {}


class _Flock(ctypes.Structure):
    _fields_ = [
        ("start", ctypes.c_longlong),
        ("length", ctypes.c_longlong),
        ("pid", ctypes.c_int),
        ("kind", ctypes.c_short),
        ("whence", ctypes.c_short),
    ]


def _bounded_json(path, limit=32768):
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("receipt too large")
    return json.loads(raw)


def _identity(pid):
    # No command line. Match the same UTC process birth used in the runtime START receipt.
    result = subprocess.run(
        ["/bin/ps", "-p", str(pid), "-o", "ppid=,lstart="],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=0.07,
        env={"LC_ALL": "C", "TZ": "UTC"},
        check=False,
    )
    parts = result.stdout.decode("ascii").split()
    if result.returncode or len(parts) != 6:
        raise ValueError("process birth unavailable")
    return int(parts[0]), " ".join(parts[1:])


def _role(root, pid, writer):
    if pid == writer:
        return "THIS_WRITER"
    try:
        ppid, birth = _identity(pid)
        for role in ("workflow", "homepage", "upload"):
            path = root / "data/state/runtime-observation" / (role + ".json")
            if path.exists() and any(
                r.get("pid") == pid and r.get("birth") == birth and not r.get("end")
                for r in _bounded_json(path)["items"]
            ):
                return role.upper()
        # Identify an actual direct child of this project's native executable by its kernel path.
        native = _bounded_json(root / "logs/shutdown-indicator/latest.json", 262144)
        if (
            native.get("pid") == ppid
            and native.get("test_instance") is False
            and native.get("financial_write") is False
        ):
            name = "A股模拟-关机指示"
            expected = root / "deploy/macos" / (name + ".app") / "Contents/MacOS" / name
            buf = ctypes.create_string_buffer(4096)
            libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
            if libproc.proc_pidpath(ppid, buf, len(buf)) > 0 and os.fsdecode(buf.value) == str(
                expected
            ):
                if _identity(pid) == (ppid, birth):
                    return "NATIVE_READER"
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        pass
    return "UNKNOWN"


def _conflict(fd, region):
    start, length = _RANGES[region]
    query = _Flock(start, length, 0, fcntl.F_WRLCK, os.SEEK_SET)
    return _Flock.from_buffer_copy(fcntl.fcntl(fd, fcntl.F_GETLK, bytes(query)))


def _sample(root, path, writer):
    if sys.platform != "darwin" or ctypes.sizeof(_Flock) != 24:
        return {"state": "UNSUPPORTED"}
    # POSIX locks belonging to a process can be dropped by closing *any* descriptor for
    # the inode. Open/close it only in this independently exec'd, non-SQLite helper.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        saved = os.fstat(fd)
        header = os.pread(fd, 100, 0)
        if (
            not stat.S_ISREG(saved.st_mode)
            or not header.startswith(b"SQLite format 3\x00")
            or header[18:20] != b"\x01\x01"
        ):
            return {"state": "UNSUPPORTED"}
        rows = {}
        for name in _RANGES:
            sample = _conflict(fd, name)
            if sample.kind in (fcntl.F_RDLCK, fcntl.F_WRLCK) and sample.pid > 0:
                rows[name] = {
                    "pid": sample.pid,
                    "mode": "READ" if sample.kind == fcntl.F_RDLCK else "WRITE",
                }
        roles = {pid: _role(root, pid, writer) for pid in {r["pid"] for r in rows.values()}}
        for name, row in rows.items():
            role = roles[row["pid"]]
            # A role learned after a reader departed cannot identify the original PID owner.
            if role not in {"UNKNOWN", "THIS_WRITER"}:
                current = _conflict(fd, name)
                kind = fcntl.F_RDLCK if row["mode"] == "READ" else fcntl.F_WRLCK
                if current.pid != row["pid"] or current.kind != kind:
                    role = "UNKNOWN"
            row["role"] = role
        if not os.path.samestat(saved, path.stat(follow_symlinks=False)):
            return {"state": "UNAVAILABLE"}
    finally:
        os.close(fd)
    return {"state": "OBSERVED" if rows else "NO_LOCK_SEEN", **rows}


def observe_prepare_lock(
    settings, account_id, target_session, operation_id, *, budget_seconds=0.25
):
    """Best-effort operational evidence only. No retries, locks, model calls, or business writes."""
    from .recording import emit_event, invocation_location

    if invocation_location() is None:
        return
    began = time.monotonic()
    evidence = {"state": "UNAVAILABLE"}
    try:
        if sys.platform != "darwin":
            evidence = {"state": "UNSUPPORTED"}
        elif budget_seconds < 0.02:
            evidence = {"state": "BUDGET_EXHAUSTED"}
        else:
            reply = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-S",
                    "-B",
                    __file__,
                    str(settings.root),
                    str(settings.database),
                    str(os.getpid()),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                timeout=min(0.35, budget_seconds),
                check=False,
                env={"LC_ALL": "C", "TZ": "UTC"},
            )
            if reply.returncode == 0 and len(reply.stdout) <= 1024:
                evidence = safe_observation(json.loads(reply.stdout)) or evidence
    except subprocess.TimeoutExpired:
        evidence = {"state": "TIMEOUT"}
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        pass
    emit_event(
        "ledger.prepare_commit",
        account_id=account_id,
        target_session=target_session,
        operation_id=operation_id,
        state="OBSERVED",
        reason="SQLITE_PREPARE_LOCK_SAMPLE",
        attempt_number=1,
        elapsed_ms=round((time.monotonic() - began) * 1000),
        lock_observation=evidence,
    )


if __name__ == "__main__":
    print(json.dumps(_sample(Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]))))
