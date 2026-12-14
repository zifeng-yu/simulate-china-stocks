"""Offline net-time audit against original invocation JSONL or verified immutable archives."""

import json
import re
import tarfile
import zlib
from collections import Counter
from datetime import timedelta
from pathlib import Path

from .net_time import _classify, _us, bands, net_union, uncertain_clock_upper, valid_target

# Only phases whose implementation is local ledger/files/computation are certified
# in old receipts. An entire network-capable provider call is never subtracted.
_LOCAL = {
    "workflow.close",
    "workflow.input_review",
    "workflow.report_daily",
    "workflow.report_plan",
    "backup.verify.core",
    "backup.verify.members",
    "backup.verify.strategy",
    "backup.verify.closure",
    "backup.evidence_inventory",
    "backup.snapshot",
    "backup.write",
    "backup.verify",
    "backup.verify_delivery",
    "strategy.assemble",
    "execution.freeze_commit",
}


def _parse(stamp):
    from datetime import datetime

    return _us(datetime.fromisoformat(stamp))


def _sources(root, start, end, boot_bounds):
    from .archive import read_verified_archive
    from .recording import MAX_EVENT_BYTES, SHANGHAI, owned

    # Invocation file and archive names use the recorder's calendar, regardless
    # of whether the caller supplied a UTC, Shanghai or other aware timestamp.
    start = start.astimezone(SHANGHAI)
    end = end.astimezone(SHANGHAI)
    # A previously started, still-open call may cross several dates without writing.
    live = {}
    issues = []
    root = Path(root).resolve(strict=True)
    base = owned(root, "logs/runtime")
    archive_base = owned(root, "data/backups/runtime")
    # No invocation can survive a witnessed shutdown or reboot.
    last_boot = max((lo for lo, hi in boot_bounds if hi <= start), default=None)
    oldest = last_boot.astimezone(SHANGHAI).date().isoformat() if last_boot else ""
    start_day = start.date().isoformat()
    last = end.date().isoformat()
    safe_name = re.compile(r"logs/runtime/\d{4}-\d{2}-\d{2}/[0-9a-f]{32}\.jsonl")

    def safe(path):
        return isinstance(path, str) and safe_name.fullmatch(path)

    for folder in base.glob("????-??-??"):
        if folder.is_symlink():
            issues.append("UNSAFE_RAW_PATH")
            continue
        if not folder.is_dir() or not oldest <= folder.name <= last:
            continue
        for path in folder.glob("*.jsonl"):
            if path.is_symlink() or not safe(str(path.relative_to(root))):
                issues.append("UNSAFE_RAW_PATH")
                continue
            with path.open("rb") as f:
                line = f.readline(MAX_EVENT_BYTES + 1)
            try:
                first = json.loads(line)
                if first.get("task") == "workflow" and _parse(first["recorded_at"]) <= _us(end):
                    if (
                        first.get("invocation_id") != path.stem
                        or first["recorded_at"][:10] != folder.name
                    ):
                        issues.append("INVOCATION_PATH_MISMATCH")
                    elif folder.name < start_day:
                        with path.open("rb") as stream:
                            stream.seek(max(0, path.stat().st_size - MAX_EVENT_BYTES - 2))
                            trailing = stream.read().splitlines()
                        tail = json.loads(trailing[-1])
                        if tail.get("event") != "END" or _parse(tail["recorded_at"]) > _us(start):
                            live[str(path.relative_to(root))] = path
                    else:
                        live[str(path.relative_to(root))] = path
            except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
                issues.append("UNREADABLE_INVOCATION_HEADER")
    archived = {}
    mandatory = {
        (start.date() + timedelta(days=i)).isoformat()
        for i in range((end.date() - start.date()).days + 1)
    }
    prior = {p.name for p in archive_base.glob("????-??-??") if oldest <= p.name < start_day}
    checked_archives = 0
    for name in sorted(mandatory | prior):
        found = (base / name).is_dir()
        for manifest in sorted((root / "data/backups/runtime" / name).glob("*.manifest.json")):
            found = True
            try:
                from .identity import MAX_MANIFEST_BYTES, read_bytes

                saved = json.loads(
                    read_bytes(owned(root, manifest.relative_to(root)), MAX_MANIFEST_BYTES)
                )

                names = [b["path"] for b in saved["manifest"]["boundaries"]]
                if not all(safe(n) and n.split("/")[2] == name for n in names):
                    raise ValueError("unsafe archive member")
                missing = [n for n in names if not owned(root, n).is_file()]
                if missing:
                    checked_archives += 1
                    if checked_archives > 32:
                        raise ValueError("archive census requires extended review")
                    _, members = read_verified_archive(root, saved["archive_path"])
                    for name_ in missing:
                        body = members[name_]
                        first = json.loads(body.split(b"\n", 1)[0])
                        if first.get("task") != "workflow" or _parse(first["recorded_at"]) > _us(
                            end
                        ):
                            continue
                        if (
                            first.get("invocation_id") != Path(name_).stem
                            or first["recorded_at"][:10] != name
                        ):
                            raise ValueError("invalid invocation path")
                        prior = archived.get(name_, b"")
                        if prior.startswith(body):
                            continue
                        if not body.startswith(prior):
                            raise ValueError("conflicting archived prefixes")
                        archived[name_] = body
            except (
                ValueError,
                TypeError,
                OSError,
                KeyError,
                RuntimeError,
                EOFError,
                tarfile.TarError,
                zlib.error,
            ):
                issues.append("ARCHIVE_CENSUS_UNVERIFIED")
        if not found and name in mandatory:
            issues.append("MISSING_DATE_CENSUS")
    return live, archived, issues


def _partition(a, b, base_kind, local, waits, sleep, *, sleep_covered):
    marks = {a, b}
    spans = [
        *(("local", x, y) for x, y in local),
        *(("idle", x, y) for x, y in waits),
        *(("sleep", x, y) for x, y in sleep),
    ]
    events = {}
    for kind, left, right in spans:
        left = max(a, left)
        right = min(b, right)
        if left < right:
            for stamp, delta in ((left, 1), (right, -1)):
                marks.add(stamp)
                events.setdefault(stamp, []).append((kind, delta))
    active = Counter()
    out = []
    previous = None
    for at in sorted(marks):
        if previous is not None:
            duration = at - previous
            mode = (
                "sleep"
                if active["sleep"]
                else "local"
                if active["local"]
                else "idle"
                if active["idle"]
                else base_kind
            )
            lo = duration if mode == "local" and sleep_covered else 0
            hi = 0 if mode in {"sleep", "idle"} else duration
            out.append([previous, at, lo, hi, mode])
        for kind, n in events.get(at, []):
            active[kind] += n
        previous = at
    return out


def _lane(rows, through, sleep, covered, boots=()):
    if not rows:
        return None
    h = rows[0]
    started = _parse(h["recorded_at"])
    last = None
    stages = {}
    local = []
    old_wait = None
    waits = []
    frames = []
    children = {}
    damaged = False
    owners = set()
    last_scope = None

    def good_clock(clock):
        return isinstance(clock, list) and len(clock) == 3 and all(type(v) is int for v in clock)

    for seq, row in enumerate(rows, 1):
        at = _parse(row["recorded_at"])
        if (
            row.get("sequence") != seq
            or row.get("invocation_id") != h.get("invocation_id")
            or row.get("task") != "workflow"
            or (seq == 1) != (row.get("event") == "START")
            or last
            and (at < last[0] or last[1] == "END")
        ):
            damaged = True
        last = (at, row["event"])
        key = row.get("stage_id")
        if row.get("stage") in _LOCAL and key:
            if row["event"] == "STAGE_START":
                stages[key] = at
            elif row["event"] in {"STAGE_END", "STAGE_ERROR"} and key in stages:
                local.append((stages.pop(key), at))
        if valid_target(row.get("target_session")):
            owners.add(row["target_session"])
        kind = row.get("kind")
        if kind == "workflow.cutoff_wait":
            old_wait = at
        if kind == "workflow.cutoff_wake" and old_wait is not None:
            waits.append((old_wait, at))
            old_wait = None
        if kind == "workflow.net_interval":
            k = row["net_kind"]
            scope = (
                isinstance(k, str)
                and k.startswith("scope:")
                and (valid_target(k[6:]) or k[6:] == "unassigned")
            )
            if (
                not scope and k not in {"network", "idle", "unknown", "unknown_concurrent", "local"}
            ) or not all(good_clock(row.get(n)) for n in ("net_from", "net_to")):
                damaged = True
            else:
                frames.append((k, row["net_from"], row["net_to"]))
                if scope:
                    last_scope = (k, row["net_to"])
        if kind == "workflow.net_transport":
            token = row.get("net_transport_id")
            if not token or token in children:
                damaged = True
                continue
            children[token] = [row, []]
        if kind == "workflow.net_ranges":
            token = row.get("net_transport_id")
            if token not in children or row["net_offset"] != len(children[token][1]):
                damaged = True
            else:
                children[token][1].extend(row["net_ranges"])
    tail = rows[-1]
    done = tail["event"] == "END"
    b = _parse(tail["recorded_at"]) if done else through
    if not done:
        for lo, hi in boots:
            if last[0] <= hi and started < lo:
                b = min(b, hi)
                break
    if b < started and done:
        raise ValueError("unplaced reversed invocation")
    if b <= started:
        return None
    def damaged_lane(reason):
        upper = b - started
        if done and h.get("net_timing_contract") == 1:
            upper = uncertain_clock_upper(h.get("net_clock"), tail.get("net_clock"), upper)
        return [[started, b, 0, upper, reason]], "damaged", done

    if damaged or tail.get("dropped_events", 0):
        return damaged_lane("damaged_receipt")
    if h.get("net_timing_contract") == 1:
        for row, intervals in children.values():
            if row.get("net_interval_count", 0) != len(intervals):
                return damaged_lane("truncated_intervals")
            if not all(good_clock(v) for v in (row["net_from"], row["net_to"])):
                return damaged_lane("invalid_transport_clock")
            if not row.get("net_coverage"):
                boundary = row.get("net_last_boundary", row["net_from"])
                initial = row.get("net_child_started", row["net_from"])
                if (not good_clock(initial) or not good_clock(boundary)
                        or not row["net_from"][0] <= initial[0] <= boundary[0]
                        or not row["net_from"][0] <= boundary[0] <= row["net_to"][0]
                        or ("net_last_boundary" in row and (row.get("net_concurrent")
                            or row.get("net_last_phase") not in {"OPEN", "RESPONSE_BODY", "CONNECT", "SEND",
                                                                "RECEIVE", "AFTER_NETWORK", "NETWORK", "WORKER_STARTED"}
                            or "net_child_started" not in row
                            or any(not good_clock(left) or not good_clock(right) or left[0] < initial[0]
                                   or right[0] > boundary[0] for left, right in intervals)))):
                    return damaged_lane("invalid_transport_clock")
                if initial != row["net_from"]:
                    frames.append(("unknown", row["net_from"], initial))
                frames.append(
                    (
                        "unknown_concurrent" if row.get("net_concurrent") else "unknown",
                        boundary,
                        row["net_to"],
                    )
                )
            if not all(good_clock(v) for v in (row["net_from"], row["net_to"])):
                return damaged_lane("invalid_transport_clock")
            for left, right in intervals:
                if not (
                    good_clock(left)
                    and good_clock(right)
                    and row["net_from"][0] <= left[0] <= right[0] <= row["net_to"][0]
                ):
                    return damaged_lane("invalid_physical_interval")
                frames.append(("network", left, right))
        if done and good_clock(h.get("net_clock")) and good_clock(tail.get("net_clock")):
            if tail["net_clock"][0] < h["net_clock"][0]:
                raise ValueError("unplaced reversed invocation")
            if last_scope and tail.get("net_tail_owner") == last_scope[0][6:]:
                frames.append((last_scope[0], last_scope[1], tail["net_clock"]))
            return bands(h["net_clock"], tail["net_clock"], frames), "timed", True
    final_owner = (tail.get("result") or {}).get("target_session")
    result = _partition(started, b, "legacy_or_open", local, waits, sleep, sleep_covered=covered)
    if done and valid_target(final_owner) and owners == {final_owner}:
        for span in result:
            span[4] += "@" + final_owner
    return result, "legacy" if done else "open", done


def _journal_expected(root, left, right):
    """Match the bounded current durable attempts to the independent process census."""
    from .recording import owned

    path = owned(root, "data/state/workflow/journal.json")
    if not path.is_file():
        return set()
    with path.open("rb") as stream:
        raw = stream.read(16 * 1024 * 1024 + 1)
    if len(raw) > 16 * 1024 * 1024:
        raise ValueError("bounded workflow journal unavailable")
    expected = set()
    for run in json.loads(raw)["runs"].values():
        for attempt in run.get("attempts", []):
            if not attempt.get("started_at") or _parse(attempt["started_at"]) >= right:
                continue
            if attempt.get("finished_at") and _parse(attempt["finished_at"]) <= left:
                continue
            where = (attempt.get("metadata") or {}).get("invocation")
            if isinstance(where, list) and len(where) == 2:
                expected.add(f"logs/runtime/{where[0]}/{where[1]}.jsonl")
            else:
                expected.add("DURABLE_ATTEMPT_WITHOUT_INVOCATION")
    return expected


def replay_net(
    root, start, end, *, now, delivered=False, sleep_coverage=None, boot_bounds=(), target=None
):
    """Verified interval census for a bounded diagnostic or an externally verified target endpoint."""
    left = _us(start)
    right = _us(end)
    if right <= left:
        return _classify(left, max(left, right), 0, 0, now=now, delivered=False)
    lanes = []
    counts = Counter()
    census = []
    sleep = []
    covered = False
    if sleep_coverage:
        earliest, latest, raw = sleep_coverage
        covered = earliest <= start and latest >= end
        sleep = [(_us(x), _us(y)) for x, y in raw]
    boots = [(_us(x), _us(y)) for x, y in boot_bounds]
    try:
        live, archive, issues = _sources(root, start, end, boot_bounds)
    except (OSError, ValueError, TypeError):
        live, archive, issues = {}, {}, ["CENSUS_UNREADABLE"]
    try:
        if _journal_expected(root, left, right) - (live.keys() | archive.keys()):
            issues.append("PERSISTENT_RUN_WITHOUT_INVOCATION")
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        issues.append("WORKFLOW_CENSUS_UNVERIFIED")
    for name in sorted(live.keys() | archive.keys()):
        try:
            if name in live:
                with live[name].open("rb") as f:
                    rows = []
                    if live[name].stat().st_size > 64_000_000:
                        raise ValueError("original exceeds audit read bound")
                    for line in f:
                        if len(line) > 100_000:
                            raise ValueError("invalid original event size")
                        if not line.endswith(b"\n"):
                            issues.append("TRUNCATED_ORIGINAL")
                            break
                        rows.append(json.loads(line))
            else:
                rows = list(map(json.loads, archive[name].splitlines()))
            # A requested historical snapshot cannot use a later END or a
            # later ownership decision to certify that earlier observation.
            rows = [row for row in rows if _parse(row["recorded_at"]) <= _us(now)]
            used = _lane(rows, right, sleep, covered, boots)
            if used:
                lane, mode, ended = used
                if any(a < right and b > left for a, b, *_ in lane):
                    lanes.append(lane)
                    counts[mode] += 1
                    census.append(
                        {"invocation_id": Path(name).stem, "evidence": mode, "ended": ended}
                    )
        except (
            ValueError,
            OSError,
            KeyError,
            TypeError,
            OverflowError,
            IndexError,
            AttributeError,
        ):
            issues.append("INVOCATION_UNVERIFIED")
    if not census:
        issues.append("NO_WORKFLOW_CENSUS")
    observed_low, observed_high = net_union(lanes, left, right, target=target)
    if issues or not census:
        # Unseen work has no positive lower bound. Sleep remains independently known.
        lanes.append(
            _partition(left, right, "missing_census", [], [], sleep, sleep_covered=covered)
        )
    low, high = net_union(lanes, left, right, target=target)
    out = _classify(
        left,
        right,
        low,
        high,
        now=now,
        delivered=delivered,
        state="UNAVAILABLE" if not census else None,
        reason="CENSUS_INCOMPLETE"
        if issues
        else "LEGACY_OR_OPEN_TRANSPORT_BOUNDARIES"
        if low != high
        else None,
    )
    out.update(
        observed_lower_seconds=observed_low / 1e6,
        observed_upper_seconds=observed_high / 1e6,
        ownership="TARGET" if target else "ALL_WORKFLOW_CALLS",
        evidence_counts=dict(counts),
        evidence_gaps=sorted(set(issues)),
        sleep_log_credited=covered,
        invocations=census,
    )
    return out
