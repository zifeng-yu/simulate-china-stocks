"""Instrument local workflow execution, actual network I/O and deliberate unlocked waits.

The parent owns every receipt. Workers write only timing tokens to an unlinked file
descriptor. Missing or truncated tokens bound the entire transport as uncertain.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import secrets
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
import zlib
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timezone

_TRACKER = ContextVar("workflow_net_tracker", default=None)
_WORKER = ContextVar("workflow_net_worker", default=None)
_WORKER_HEALTH = ContextVar("workflow_net_health", default=None)
_ACTIVE_TRACKERS = set()
_TRACKER_LOCK = threading.RLock()
_FAMILY = {"market", "disclosure", "model"}
_ENV = "CHINA_STOCK_SIM_NET_TRACE"
_MAX_TRACE = 128 * 1024
_PROTOCOL = 1
_CLOCK_BOUNDS_VERSION = 2


def stamp():
    """Comparable UTC microseconds plus awake/continuous clocks from this boot."""
    try:
        wall = time.time_ns() // 1000
    except (OSError, ValueError):
        wall = round(datetime.now(timezone.utc).timestamp() * 1e6)
        return [wall, -1, -1]
    try:
        if hasattr(time, "CLOCK_UPTIME_RAW") and hasattr(time, "CLOCK_MONOTONIC_RAW"):
            return [
                wall,
                time.clock_gettime_ns(time.CLOCK_UPTIME_RAW) // 1000,
                time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW) // 1000,
            ]
        if hasattr(time, "CLOCK_BOOTTIME"):
            return [
                wall,
                time.monotonic_ns() // 1000,
                time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1000,
            ]
    except (OSError, ValueError, AttributeError):
        pass
    return [wall, -1, -1]


def _write_token(descriptor, action, point):
    if descriptor is None:
        return
    try:
        payload = (action + " " + ",".join(map(str, point)) + "\n").encode("ascii")
        if os.fstat(descriptor).st_size >= _MAX_TRACE or os.write(descriptor, payload) != len(
            payload
        ):
            raise OSError("incomplete timing token")
    except OSError:
        health = _WORKER_HEALTH.get()
        if health is not None:
            health[0] = False


@contextmanager
def transport_worker(token=None):
    """Call in the spawned worker; finish writes a separate positive coverage witness."""
    descriptor = None
    own = False
    if token is not None or _ENV in os.environ:
        try:
            if token is None:
                fd, secret = os.environ[_ENV].split(":", 1)
                descriptor = int(fd)
            else:
                handle, secret = token
                descriptor = handle.detach()
                own = True
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 0
                or os.pread(descriptor, 33, 0) != (secret + "\n").encode("ascii")
            ):
                raise ValueError("invalid private transport descriptor")
        except (ValueError, OSError, TypeError, AttributeError, EOFError, UnicodeError):
            if own and descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
            descriptor = None
            own = False
    context = _WORKER.set(descriptor)
    alive = [True]
    health = _WORKER_HEALTH.set(alive)
    _write_token(descriptor, "B", stamp())
    try:
        yield
    finally:
        _write_token(descriptor, "E" if alive[0] else "?", stamp())
        _WORKER_HEALTH.reset(health)
        _WORKER.reset(context)
        if own:
            try:
                os.close(descriptor)
            except OSError:
                pass


def worker_recording_enabled():
    return _WORKER.get() is not None


@contextmanager
def network_wait(family=None, *, phase=None):
    """Scope only synchronous socket/HTTP communication, excluding local parsing."""
    fd = _WORKER.get()
    tracker = _TRACKER.get()
    if fd is None and tracker is None:
        yield
        return
    begin = stamp()
    uncertain = (
        threading.current_thread() is not threading.main_thread() or threading.active_count() > 1
    )
    if fd is not None and uncertain:
        health = _WORKER_HEALTH.get()
        if health is not None:
            health[0] = False
    pending = tracker.open("unknown", begin) if fd is None and tracker is not None else None
    # A worker killed before its final health marker must still expose concurrency.
    if fd is not None and uncertain:
        _write_token(fd, "?", begin)
    phase_tag = phase if phase in {"OPEN", "RESPONSE_BODY", "CONNECT", "SEND", "RECEIVE"} else None
    _write_token(fd, "N:" + phase_tag if phase_tag else "N", begin)
    try:
        yield
    finally:
        end = stamp()
        if fd is not None and not uncertain and threading.active_count() > 1:
            health = _WORKER_HEALTH.get()
            if health is not None:
                health[0] = False
            _write_token(fd, "?", end)
        _write_token(fd, "n", end)
        if fd is None and tracker is not None:
            tracker.closed(pending)
            tracker.interval(
                "unknown_concurrent" if uncertain or threading.active_count() > 1 else "network",
                begin,
                end,
                family if family in _FAMILY else "market",
            )


def _detached_token(handle, secret):
    return handle, secret


class _SpawnToken:
    def __init__(self, fd, secret):
        self.fd, self.secret = fd, secret

    def __reduce__(self):
        # Defer DupFd until spawn's Popen is active. Failed starts need no
        # resource-sharer socket or outstanding cached descriptor.
        from multiprocessing.reduction import DupFd

        try:
            handle = DupFd(self.fd)
        except (OSError, ValueError, RuntimeError):
            handle = None
        return _detached_token, (handle, self.secret)


def _before_descriptor_spawn(error, command, descriptor):
    """Recognize only the pinned CPython POSIX constructor before it acquired a child.

    subprocess.run also raises OSError from communicate()/wait(), after dispatch.
    A platform or runtime with no independently recognizable construction frame
    cannot authorize another request.
    """
    if error.errno not in {errno.EBADF, errno.EACCES, errno.EPERM, errno.EINVAL}:
        return False
    execute = getattr(getattr(subprocess.Popen, "_execute_child", None), "__code__", None)
    init = getattr(subprocess.Popen.__init__, "__code__", None)
    tb = error.__traceback__
    constructed = None
    while tb:
        frame = tb.tb_frame
        if frame.f_code is init:
            constructed = frame.f_locals.get("self")
        if frame.f_code is execute:
            values = frame.f_locals
            return (
                constructed is not None
                and values.get("self") is constructed
                and getattr(constructed, "pid", -1) is None
                and getattr(constructed, "_child_created", True) is False
                and getattr(constructed, "args", None) == command
                and tuple(values.get("pass_fds", ())) == (descriptor,)
            )
        tb = tb.tb_next
    return False


class _Transport:
    def __init__(self, active):
        self.file = None
        self.secret = None
        self.partial_start = None
        self.last_phase = None
        self.last_boundary = None
        if active:
            try:
                self.secret = secrets.token_hex(16)
                self.file = tempfile.TemporaryFile()
                if os.write(self.file.fileno(), (self.secret + "\n").encode("ascii")) != 33:
                    raise OSError("incomplete private descriptor")
            except OSError:
                self.close()

    def subprocess_kwargs(self, env=None):
        try:
            fd = self.file.fileno() if self.file is not None else -1
            os.fstat(fd)
        except (OSError, ValueError):
            return {} if env is None else {"env": env}
        return {
            "pass_fds": (fd,),
            "env": {**(os.environ if env is None else env), _ENV: f"{fd}:{self.secret}"},
        }

    def run(self, runner, command, **options):
        """Preserve the caller's subprocess API and never reissue a dispatched request."""
        transport = self.subprocess_kwargs(options.pop("env", None))
        began = time.monotonic()
        try:
            return runner(command, **options, **transport)
        except OSError as exc:
            fds = transport.get("pass_fds", ())
            if len(fds) != 1 or not _before_descriptor_spawn(exc, command, fds[0]):
                raise
        # The worker reads its entire request from stdin before any source call.
        # Popen never returned a child to communicate(), so no input was sent.
        if options.get("timeout") is not None:
            available = options["timeout"] - (time.monotonic() - began)
            if available <= 0:
                raise subprocess.TimeoutExpired(command, options["timeout"])
            options["timeout"] = available
        env = {k: v for k, v in transport["env"].items() if k != _ENV}
        return runner(command, env=env, **options)

    def spawn_token(self):
        if self.file is None:
            return None
        return _SpawnToken(self.file.fileno(), self.secret)

    def decode(self, begin, end):
        self.partial_start = self.last_boundary = self.last_phase = None
        if self.file is None:
            return False, []
        try:
            data = os.pread(self.file.fileno(), _MAX_TRACE + 1, 0)
            if len(data) >= _MAX_TRACE or not data.endswith(b"\n"):
                return False, []
            lines = data.decode("ascii").splitlines()
            if lines.pop(0) != self.secret:
                return False, []
            points = []
            for line in lines:
                tag, raw = line.split(" ", 1)
                ticks = list(map(int, raw.split(",")))
                if len(ticks) != 3 or not begin[0] <= ticks[0] <= end[0]:
                    return False, []
                points.append((tag, ticks))
            if not points or points[0][0] != "B":
                return False, []
            intervals = []
            opening = None
            previous = points[0][1][0]
            complete = False
            last_phase = "WORKER_STARTED"
            boundary = points[0][1]
            for tag, ticks in points[1:]:
                if complete or ticks[0] < previous:
                    return False, []
                previous = ticks[0]
                if tag in {"N", "N:OPEN", "N:RESPONSE_BODY", "N:CONNECT", "N:SEND", "N:RECEIVE"} and opening is None:
                    opening = ticks
                    last_phase = tag.partition(":")[2] or "NETWORK"
                elif tag == "n" and opening is not None:
                    intervals.append((opening, ticks))
                    opening = None
                    last_phase = "AFTER_NETWORK"
                elif tag == "E" and opening is None:
                    complete = True
                else:
                    return False, []
                boundary = ticks
            self.partial_start = points[0][1]
            self.last_phase = last_phase
            self.last_boundary = boundary
            return complete, intervals
        except (ValueError, TypeError, UnicodeError, IndexError, OSError):
            return False, []

    def close(self):
        if self.file is not None:
            try:
                self.file.close()
            except OSError:
                pass
            self.file = None


@contextmanager
def transport_capture(family):
    """Bind the physical evidence of one child to this synchronous parent invocation."""
    tracker = _TRACKER.get()
    enabled = tracker is not None and family in _FAMILY
    trace = _Transport(enabled)
    begin = stamp() if enabled else None
    concurrency = threading.active_count() > 1
    pending = tracker.open("unknown", begin) if enabled else None
    try:
        yield trace
    finally:
        if enabled:
            ended = stamp()
            complete, net = trace.decode(begin, ended)
            tracker.closed(pending)
            tracker.transport(
                begin,
                ended,
                family,
                complete and bool(net),
                net,
                concurrency or threading.active_count() > 1,
                partial_start=trace.partial_start if not complete else None,
                partial_boundary=trace.last_boundary if not complete else None,
                last_phase=trace.last_phase if not complete else None,
            )
        trace.close()


@contextmanager
def idle_wait():
    """Only explicitly voluntary, nonworking workflow waits belong here."""
    tracker = _TRACKER.get()
    if tracker is None:
        yield
        return
    begin = stamp()
    concurrent = (
        threading.current_thread() is not threading.main_thread() or threading.active_count() > 1
    )
    pending = tracker.open("unknown_concurrent" if concurrent else "idle", begin)
    try:
        yield
    finally:
        tracker.closed(pending)
        kind = "unknown_concurrent" if concurrent or threading.active_count() > 1 else "idle"
        tracker.interval(kind, begin, stamp(), "cooldown")


@contextmanager
def local_work():
    """Declare a concurrent independent business lane that owns local work in this span."""
    tracker = _TRACKER.get()
    if tracker is None:
        with _TRACKER_LOCK:
            if len(_ACTIVE_TRACKERS) == 1:
                tracker = next(iter(_ACTIVE_TRACKERS))
    begin = stamp() if tracker else None
    try:
        yield
    finally:
        if tracker:
            tracker.interval("local", begin, stamp(), "concurrent")


@contextmanager
def possible_transport(family):
    """Preserve bounds for injected/legacy providers with no instrumented physical route."""
    tracker = _TRACKER.get()
    if tracker is None:
        yield
        return
    prior = tracker.routes
    begin = stamp()
    pending = tracker.open("unknown", begin)
    try:
        yield
    finally:
        tracker.closed(pending)
        if tracker.routes == prior:
            tracker.interval(
                "unknown", begin, stamp(), family if family in _FAMILY else "unverified"
            )


def scope_round_started():
    tracker = _TRACKER.get()
    if not tracker:
        return None
    tracker.in_round = True
    return stamp()


def scope_round_finished(start, result):
    tracker = _TRACKER.get()
    if tracker is None or start is None:
        return
    owner = result.get("target_session") if isinstance(result, dict) else None
    if not valid_target(owner):
        owner = "unassigned"
    with tracker.lock:
        end = stamp()
        tracker.interval(
            "scope:" + owner, start if tracker.last_scope else tracker.start, end, "ownership"
        )
        tracker.in_round = False
        tracker.last_scope = end
        tracker.last_owner = owner


def valid_target(owner):
    try:
        return isinstance(owner, str) and owner == date.fromisoformat(owner).isoformat()
    except ValueError:
        return False


def _us(at):
    if not isinstance(at, datetime) or at.utcoffset() is None:
        raise ValueError("timezone-aware timestamp required")
    return int(round(at.timestamp() * 1_000_000))


def _iso(us):
    return datetime.fromtimestamp(us / 1e6, timezone.utc).isoformat()


def _hash(value):
    return hashlib.sha256(
        json.dumps(value, separators=(",", ":"), sort_keys=True).encode()
    ).hexdigest()


# One row per real workflow invocation. The hot query reads scalar columns. Only
# overlapping or window-crossing calls need their bounded, compressed interval proof.
_STORE = "data/normalized/runtime-evidence/workflow-time.sqlite3"
_MAX_FRAMES = 24000


def _db(root, write=False):
    from .recording import owned

    path = owned(root, _STORE)
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=0.15)
    else:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.15)
        conn.execute("pragma query_only=on")
    conn.row_factory = sqlite3.Row
    return conn


def _awake_span(a, b):
    width = b[0] - a[0]
    if width < 0 or min(a[1:] + b[1:]) < 0:
        return None
    elapsed = b[2] - a[2]
    awake = b[1] - a[1]
    if min(elapsed, awake) < 0 or awake > elapsed + 2_000:
        return None
    suspended = max(0, elapsed - awake)
    projected = max(0, width - suspended)
    drift = abs(width - elapsed)
    # The awake and continuous kernel counters measure the interval independently
    # of calendar adjustments. Charge an observed UTC discrepancy to uncertainty
    # instead of dropping a full interval just above the two-read jitter band.
    if drift > 2_000:
        if drift >= min(width, elapsed):
            return 0, max(width, awake)
        return max(0, min(projected, awake) - drift), max(projected, awake)
    upper = max(projected, awake, width if 0 < suspended <= 2 else 0)
    return min(projected, awake), upper


def uncertain_clock_upper(start, end, wall_width):
    """Keep independently measured awake time when a wall jump dislocates a receipt."""
    if not all(
        isinstance(point, (list, tuple)) and len(point) == 3 and type(point[1]) is int
        and point[1] >= 0 for point in (start, end)
    ):
        return wall_width
    return max(wall_width, end[1] - start[1])


def bands(begin, end, frames):
    """Produce disjoint per-process UTC intervals with certified local lower/upper microseconds."""
    if end[0] <= begin[0]:
        return []
    events = {}
    conflicting = False

    def point(p):
        nonlocal conflicting
        old, changes = events.setdefault(p[0], [p, []])
        if max(abs(x - y) for x, y in zip(old[1:], p[1:])) > 2_000:
            conflicting = True
        return changes

    def dislocated():
        width = end[0] - begin[0]
        upper = uncertain_clock_upper(begin, end, width)
        return [[begin[0], end[0], 0, upper, "unknown_clock"]]

    point(begin)
    point(end)
    for kind, a, b in frames:
        if b[0] < a[0] or a[0] < begin[0] or b[0] > end[0]:
            return dislocated()
        point(a).append((kind, 1))
        point(b).append((kind, -1))
    if conflicting:
        return dislocated()
    prev = None
    active = {}
    output = []
    for _, (current, changes) in sorted(events.items()):
        if prev is not None:
            if current[1] + 2_000 < prev[1] or current[2] + 2_000 < prev[2]:
                return dislocated()
            width = current[0] - prev[0]
            awake = _awake_span(prev, current)
            if active.get("local"):
                mode = "local"
            elif active.get("unknown_concurrent"):
                mode = "unknown_concurrent"
            elif active.get("network"):
                mode = "network"
            elif active.get("idle"):
                mode = "idle"
            elif active.get("unknown"):
                mode = "unknown_transport"
            else:
                mode = "local"
            if mode in {"network", "idle"}:
                low = high = 0
            elif awake is None:
                low, high, mode = 0, width, "unknown_clock"
            else:
                low = awake[0] if mode == "local" else 0
                high = awake[1]
            owners = [key[6:] for key, n in active.items() if n and key.startswith("scope:")]
            if len(owners) == 1 and valid_target(owners[0]):
                mode += "@" + owners[0]
            output.append([prev[0], current[0], low, high, mode])
        for kind, n in changes:
            active[kind] = active.get(kind, 0) + n
        prev = current
    return output


def net_union(lanes, left, right, *, target=None):
    """Union local work across independent processes. Sleep placement can itself be bounded."""
    changes = {}
    clock_excess = 0

    def add(at, change):
        changes.setdefault(at, []).append(change)

    for i, spans in enumerate(lanes):
        for a, b, lo, hi, kind in spans:
            if target:
                owner = kind.partition("@")[2]
                if owner and owner != target:
                    continue
                if not owner:
                    lo = 0
            start = max(left, a)
            end = min(right, b)
            if start < end:
                # A backward adjustment can put measured awake time beyond UTC width.
                # Its placement is unknown. Retain the excess once per intersecting span.
                clock_excess += max(0, hi - (b - a))
                add(start, (i, (a, b, lo, hi, kind)))
                add(end, (i, None))
    low = high = 0
    active = {}
    previous = None
    for at, events in sorted(changes.items()):
        if previous is not None and active:
            length = at - previous
            limits = [
                (max(0, lo - (b - a - length)), min(length, hi))
                for a, b, lo, hi, _ in active.values()
            ]
            low += max(lower for lower, _ in limits)
            high += min(length, sum(h for _, h in limits))
        # At coincident ends/starts, leave the new interval active.
        for key, row in sorted(events, key=lambda e: e[1] is not None):
            if row is None:
                active.pop(key, None)
            else:
                active[key] = row
        previous = at
    return low, high + clock_excess


def recording_unavailable(root):
    now = stamp()[0]
    _mark_gap(root, now, now)


def _mark_gap(root, start, end):
    from .recording import owned

    try:
        for day_number in {start // 86_400_000_000, end // 86_400_000_000}:
            marker = owned(root, _STORE + ".gap-" + str(day_number))
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch(exist_ok=True)
    except (OSError, ValueError, TypeError):
        pass


class _Tracker:
    def __init__(self, recorder, start):
        self.recorder = recorder
        self.start = start
        self.frames = []
        self.pending = {}
        self.routes = 0
        self.torn = False
        self.last_flush = start
        self.lock = threading.RLock()
        self.in_round = False
        self.last_scope = None
        self.last_owner = None
        self.main = threading.get_ident()
        self.stored = False

    def open(self, kind, point):
        key = object()
        with self.lock:
            self.pending[key] = (kind, point)
            self.maybe_flush(point)
        return key

    def closed(self, key):
        with self.lock:
            self.pending.pop(key, None)

    def _raw(self, event, **fields):
        from .recording import _record

        _record(self.recorder, "EVENT", kind=event, event_version=1, **fields)

    def interval(self, kind, left, right, family):
        with self.lock:
            if kind == "network":
                self.routes += 1
            self._append(kind, left, right)
            self._raw(
                "workflow.net_interval",
                net_kind=kind,
                net_family=family,
                net_from=left,
                net_to=right,
            )
            self.maybe_flush(right)

    def _append(self, kind, a, b):
        if len(self.frames) >= _MAX_FRAMES or len(a) != 3 or len(b) != 3 or b[0] < a[0]:
            self.torn = True
            return
        self.frames.append((kind, a, b))

    def transport(self, begin, end, family, complete, network, concurrent=False, *,
                  partial_start=None, partial_boundary=None, last_phase=None):
        with self.lock:
            self.routes += 1
            token = f"{self.routes:032x}"
            if threading.get_ident() != self.main or concurrent:
                complete = False
                # A non-owning worker cannot prove the main execution was idle.
                self._append("unknown_concurrent", begin, end)
                self._raw(
                    "workflow.net_transport",
                    net_transport_id=token,
                    net_family=family,
                    net_from=begin,
                    net_to=end,
                    net_coverage=False,
                    net_concurrent=True,
                )
                self.maybe_flush(end)
                return
            if not complete:
                if partial_start is not None:
                    self._append("unknown", begin, partial_start)
                self._append("unknown", partial_boundary or begin, end)
            for left, right in network:
                self._append("network", left, right)
            self._raw(
                "workflow.net_transport",
                net_transport_id=token,
                net_family=family,
                net_from=begin,
                net_to=end,
                net_coverage=complete,
                net_interval_count=len(network),
                **({"net_child_started": partial_start, "net_last_boundary": partial_boundary, "net_last_phase": last_phase}
                   if partial_boundary is not None else {}),
            )
            for offset in range(0, len(network), 24):
                self._raw(
                    "workflow.net_ranges",
                    net_transport_id=token,
                    net_family=family,
                    net_from=begin,
                    net_offset=offset,
                    net_ranges=network[offset : offset + 24],
                )
            self.maybe_flush(end)

    def maybe_flush(self, point):
        if point[0] - self.last_flush[0] >= 15_000_000:
            self.save(point, False)

    def save(self, point, finished):
        with self.lock:
            start = self.start[0]
            ended = point[0]
            if ended < start:
                _mark_gap(self.recorder.root, start, ended)
                self.torn = True
                ended = start
            frames = self.frames + [(kind, left, point) for kind, left in self.pending.values()]
            if self.last_scope and finished and not self.in_round:
                frames.append(("scope:" + self.last_owner, self.last_scope, point))
            rows = bands(self.start, point, frames)
            if self.torn or self.recorder.dropped:
                upper = uncertain_clock_upper(self.start, point, ended - start)
                rows = [[start, ended, 0, upper, "unknown_telemetry"]]
            low = sum(v[2] for v in rows)
            high = sum(v[3] for v in rows)
            blob = zlib.compress(json.dumps(rows, separators=(",", ":")).encode(), 1)
            identity = self.recorder.invocation_id
            digest = hashlib.sha256(blob).hexdigest()
            owners = {v[4].partition("@")[2] for v in rows}
            scope = next(iter(owners)) if len(owners) == 1 else "mixed"
            summary = [identity, start, ended, int(finished), low, high, scope, digest]
            try:
                c = _db(self.recorder.root, True)
                try:
                    with c:
                        if not self.stored:
                            c.execute(
                                "create table if not exists coverage (version integer primary key, first_us integer not null)"
                            )
                            c.execute("""create table if not exists calls (identity text primary key,start_us integer not null,
                                last_us integer not null,ended integer not null,lower_us integer not null,upper_us integer not null,
                                scope text not null,ranges_sha text not null,summary_sha text not null,ranges blob not null)""")
                            c.execute("create index if not exists calls_started on calls(start_us)")
                            c.execute(
                                "insert into coverage values (?,?) on conflict(version) do update set first_us=min(first_us,excluded.first_us)",
                                (_PROTOCOL, start),
                            )
                        c.execute(
                            "insert or replace into calls values (?,?,?,?,?,?,?,?,?,?)",
                            (*summary, _hash([_CLOCK_BOUNDS_VERSION, *summary]), blob),
                        )
                    self.stored = True
                    self.last_flush = point
                finally:
                    c.close()
            except (OSError, ValueError, sqlite3.Error):
                # Unindexed calls can disappear from the six most recent service
                # receipts. A tiny persistent marker protects a later hot reader.
                self.stored = False
                _mark_gap(self.recorder.root, start, ended)
            return {
                "lower_us": low,
                "upper_us": high,
                "ranges_sha256": digest,
                "stored": self.stored,
                "complete_telemetry": not (self.torn or self.recorder.dropped),
            }


def begin_process(recorder, point):
    tracker = _Tracker(recorder, point)
    token = _TRACKER.set(tracker)
    tracker.save(point, False)
    with _TRACKER_LOCK:
        _ACTIVE_TRACKERS.add(tracker)
    return tracker, token


def ending_fields(handle):
    if not handle:
        return {}
    tracker, _ = handle
    return {
        "net_clock": stamp(),
        "net_tail_owner": None if tracker.in_round else tracker.last_owner,
    }


def end_process(handle, point):
    tracker, token = handle
    try:
        return tracker.save(point, True)
    finally:
        _TRACKER.reset(token)
        with _TRACKER_LOCK:
            _ACTIVE_TRACKERS.discard(tracker)


def _classify(left, right, low, high, *, now, delivered, state=None, reason=None):
    if low < 0 or low > max(0, right - left) or high < low:
        raise ValueError("invalid time bounds")
    within = None
    if low > 5_400_000_000:
        within = False
        goal = "NET_BUDGET_EXCEEDED"
    elif not delivered:
        goal = "AWAITING_DELIVERY"
    elif high <= 5_400_000_000 and state != "UNAVAILABLE":
        within = True
        goal = "DELIVERED_WITHIN_NET_BUDGET"
    else:
        goal = "DELIVERED_NET_EVIDENCE_INSUFFICIENT"
    return {
        "measurement_scope": "workflow_net_runtime",
        "contract_version": _PROTOCOL,
        "clock_bounds_version": _CLOCK_BOUNDS_VERSION,
        "state": state or ("EXACT" if low == high else "BOUNDED"),
        "start": _iso(left),
        "through": _iso(right),
        "as_of": now.isoformat(),
        "lower_seconds": round(low / 1e6, 6),
        "upper_seconds": round(high / 1e6, 6),
        "net_seconds": round(low / 1e6, 6) if low == high and state != "UNAVAILABLE" else None,
        "budget_seconds": 5400,
        "delivery_complete": bool(delivered),
        "reason": reason,
        "within_time_budget": within,
        "goal_state": goal,
    }


def read_target_net(root, day, target, *, now, through=None, delivered=False, start=None):
    """Read the scoped derived index. An unsigned end of delivery must never grant a pass."""
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Asia/Shanghai")
    if day >= target:
        raise ValueError("invalid target scope")
    anchor = start or datetime.fromisoformat(day + "T18:10:00").replace(tzinfo=tz)
    left = _us(anchor)
    right = max(left, _us(min(through, now) if through else now))
    # Completion requires the caller's verified physical endpoint.
    complete = bool(delivered and through is not None and anchor <= through <= now)
    try:
        from .recording import owned

        if right - left > 366 * 86_400_000_000:
            raise ValueError("timing query too large")
        if any(
            owned(root, _STORE + ".gap-" + str(n)).exists()
            for n in range(left // 86_400_000_000, right // 86_400_000_000 + 1)
        ):
            raise ValueError("a projection write was lost; replay original receipts")
        conn = _db(root)
        try:
            conn.execute("begin")
            cover = conn.execute(
                "select first_us from coverage where version=?", (_PROTOCOL,)
            ).fetchone()
            rows = conn.execute(
                """select identity,start_us,last_us,ended,lower_us,upper_us,scope,ranges_sha,summary_sha from calls
              where start_us<? and (last_us>? or ended=0) order by start_us limit 4097""",
                (right, left),
            ).fetchall()
            if not cover or len(rows) > 4096:
                raise ValueError("index coverage unavailable")
            if right == left:
                return _classify(
                    left, right, 0, 0, now=now, delivered=False, reason="WINDOW_NOT_STARTED"
                )
            if not rows:
                return _classify(
                    left,
                    right,
                    0,
                    right - left,
                    now=now,
                    delivered=complete,
                    state="UNAVAILABLE",
                    reason="NO_WORKFLOW_CENSUS",
                )
            lanes = []
            finished = 0
            prior_clock_bounds = 0
            opened = 0
            previous_end = left
            expanded = 0
            for index, row in enumerate(rows):
                ident, a, b, done, lo, hi, scope, ranges_sha, summary_sha = tuple(row)
                fields = [ident, a, b, done, lo, hi, scope, ranges_sha]
                current_bounds = _hash([_CLOCK_BOUNDS_VERSION, *fields]) == summary_sha
                if ((not current_bounds and (_hash(fields) != summary_sha or hi > b - a))
                        or lo < 0 or lo > b - a or hi < lo):
                    raise ValueError("invalid derived summary")
                prior_clock_bounds += int(not current_bounds)
                other_start = rows[index + 1]["start_us"] if index + 1 < len(rows) else right
                if (
                    scope != "mixed"
                    and hi <= b - a
                    and left <= a
                    and b <= right
                    and previous_end <= a
                    and b <= other_start
                ):
                    lane = [[a, b, lo, hi, "whole_invocation@" + scope]]
                else:
                    blob = conn.execute(
                        "select ranges from calls where identity=?", (ident,)
                    ).fetchone()[0]
                    if len(blob) > 4_000_000 or hashlib.sha256(blob).hexdigest() != ranges_sha:
                        raise ValueError("invalid derived intervals")
                    raw = zlib.decompressobj().decompress(blob, 8_000_001)
                    expanded += len(raw)
                    if len(raw) > 8_000_000 or expanded > 16_000_000:
                        raise ValueError("derived intervals exceed bound")
                    lane = json.loads(raw)
                if done:
                    finished += 1
                else:
                    opened += 1
                    if b < right:
                        lane.append([b, right, 0, right - b, "pending_or_interrupted"])
                previous_end = max(previous_end, b if done else right)
                lanes.append(lane)
            # Independently recorded recent boundaries expose a missed projection write.
            from .service_receipts import _file, _read

            known = {row["identity"] for row in rows}
            for service in _read(_file(root, "workflow.json")).get("items", []):
                if service.get("id") in known or not service.get("start"):
                    continue
                a = _us(datetime.fromisoformat(service["start"]))
                b = _us(datetime.fromisoformat(service["end"])) if service.get("end") else right
                if a < right and b > left:
                    lanes.append([[a, b, 0, b - a, "original_missing_from_projection"]])
                    opened += 1
            coverage_start = cover["first_us"]
            if coverage_start > left:
                stop = min(coverage_start, right)
                lanes.append([[left, stop, 0, stop - left, "pre_instrumentation"]])
            low, high = net_union(lanes, left, right, target=target)
            out = _classify(
                left,
                right,
                low,
                high,
                now=now,
                delivered=complete,
                reason="BEFORE_TIMING_CONTRACT"
                if coverage_start > left
                else "OPEN_OR_INTERRUPTED_INVOCATION"
                if opened
                else None,
            )
            out.update(
                completed_invocations=finished,
                pending_invocations=opened,
                coverage_from=_iso(coverage_start),
            )
            out['prior_clock_bounds_calls'] = prior_clock_bounds
            return out
        finally:
            conn.close()
    except (OSError, sqlite3.Error, ValueError, TypeError, zlib.error):
        return _classify(
            left,
            right,
            0,
            right - left,
            now=now,
            delivered=complete,
            state="UNAVAILABLE",
            reason="TIMING_EVIDENCE_UNAVAILABLE",
        )
