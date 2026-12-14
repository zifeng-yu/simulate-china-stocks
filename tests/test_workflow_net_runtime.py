"""Contract checks use synthetic clocks and local subprocesses; no source or model contact."""

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from china_stock_sim.runtime import net_time as net
from china_stock_sim.runtime import net_time_history as history
from china_stock_sim.runtime import recording

DAY = "2026-12-03"
TARGET = "2026-12-04"
NEXT = "2026-12-07"
BASE = datetime(2026, 12, 3, 10, 10, tzinfo=timezone.utc)
BASE_US = net._us(BASE)


def clock(seconds, *, asleep=0):
    micros = round(seconds * 1e6)
    return [BASE_US + micros, micros - round(asleep * 1e6), micros]


def seconds(frames, end=20, target=None, end_clock=None):
    lanes = [net.bands(clock(0), end_clock or clock(end), frames)]
    return tuple(
        value / 1e6 for value in net.net_union(lanes, BASE_US, clock(end)[0], target=target)
    )


@pytest.mark.parametrize(
    ("frames", "expected"),
    [
        ([("network", clock(2), clock(9)), ("idle", clock(8), clock(15))], (7, 7)),
        ([("unknown", clock(2), clock(10)), ("network", clock(3), clock(5))], (12, 18)),
        ([("network", clock(2), clock(10)), ("local", clock(3), clock(7))], (16, 16)),
        ([("unknown_concurrent", clock(2), clock(12)), ("network", clock(2), clock(12))], (10, 20)),
        (
            [("scope:" + TARGET, clock(0), clock(12)), ("scope:" + NEXT, clock(12), clock(20))],
            (20, 20),
        ),
        ([("network", clock(10), clock(2))], (0, 20)),
    ],
)
def test_interval_union_properties(frames, expected):
    assert seconds(frames) == expected


def test_sleep_clock_jump_ownership_and_parallel_business():
    assert seconds([], end_clock=clock(20, asleep=15)) == (5, 5)
    assert seconds([], end_clock=[clock(20)[0], 0, 5_000_000]) == (0, 20)
    clock_drift = net.bands(clock(0), [clock(20)[0], 19_999_999, 20_000_000], [])
    assert net.net_union([clock_drift], BASE_US, clock(20)[0]) == (19_999_999, 20_000_000)
    frames = [("scope:" + TARGET, clock(0), clock(3)), ("scope:" + NEXT, clock(4), clock(20))]
    assert seconds(frames, target=TARGET) == (3, 4)
    one = net.bands(clock(0), clock(20), [("network", clock(2), clock(12))])
    two = net.bands(clock(4), clock(8), [])
    assert net.net_union([one, two], BASE_US, clock(20)[0]) == (14_000_000, 14_000_000)


def test_clip_location_of_sleep_cannot_spurious_localize():
    value = net.bands(clock(0), clock(20, asleep=15), [])
    assert net.net_union([value], clock(8)[0], clock(12)[0]) == (0, 4_000_000)


@pytest.mark.parametrize(
    ("low", "high", "complete", "expected"),
    [
        (5_400_000_000, 5_400_000_000, True, True),
        (5_400_000_001, 5_400_000_001, False, False),
        (1, 5_400_000_001, True, None),
        (3, 3, False, None),
    ],
)
def test_budget_uses_exact_microseconds_and_complete_delivery(low, high, complete, expected):
    assert (
        net._classify(0, high, low, high, now=BASE, delivered=complete)["within_time_budget"]
        is expected
    )


def _rows(root):
    (path,) = root.glob("logs/runtime/*/*.jsonl")
    return [json.loads(row) for row in path.read_text().splitlines()]


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(recording, "_identity", lambda _: {"state": "UNAVAILABLE"})
    return tmp_path


CHILD = """
import os,sys,time
from china_stock_sim.runtime.net_time import transport_worker,network_wait,worker_recording_enabled
with transport_worker():
    if not worker_recording_enabled():
        sys.exit(12)
    mode=sys.argv[1]
    if mode!='silent':
        with network_wait('model'):
            time.sleep(.025)
            if mode=='killed':
                os._exit(9)
            if mode=='failed':
                raise ValueError('controlled')
    time.sleep(.01)
"""


@pytest.mark.parametrize(
    ("mode", "success", "exact"),
    [
        ("valid", True, True),
        ("failed", False, True),
        ("killed", False, False),
        ("silent", True, False),
    ],
)
def test_observed_entry_child_protocol_and_independent_raw_replay(project, mode, success, exact):
    result = {"target_session": TARGET, "state": "COMPLETE"}

    def work():
        marker = net.scope_round_started()
        with net.transport_capture("model") as trace:
            env = {**os.environ, "PYTHONPATH": str(Path(net.__file__).resolve().parents[2])}
            process = subprocess.run(
                [sys.executable, "-B", "-c", CHILD, mode],
                capture_output=True,
                **trace.subprocess_kwargs(env),
            )
            assert (process.returncode == 0) is success
        with net.idle_wait():
            time.sleep(0.003)
        net.scope_round_finished(marker, result)
        return result, 0

    assert recording.run_observed(project, "workflow", work) == (result, 0)
    rows = _rows(project)
    assert rows[-1]["event"] == "END"
    before, after = (
        datetime.fromtimestamp(row["net_clock"][0] / 1e6, timezone.utc)
        for row in [rows[0], rows[-1]]
    )
    raw = history.replay_net(
        project, before, after, now=after + timedelta(seconds=1), delivered=True, target=TARGET
    )
    view = net.read_target_net(
        project, DAY, TARGET, now=after, through=after, delivered=True, start=before
    )
    assert row_value(raw) == row_value(view)
    route = next(r for r in rows if r.get("kind") == "workflow.net_transport")
    assert route["net_coverage"] is exact
    if exact:
        assert (
            0
            < view["lower_seconds"]
            <= view["upper_seconds"]
            < (after - before).total_seconds() - 0.02
        )
        assert view["upper_seconds"] - view["lower_seconds"] < 0.002
    else:
        assert view["upper_seconds"] > view["lower_seconds"]
    assert view["within_time_budget"] is True


def row_value(value):
    return value["state"], value["lower_seconds"], value["upper_seconds"]


def test_unindexed_original_corrupt_store_and_denied_fd_never_change_callback(project, monkeypatch):
    def denied(*unused, **kwargs):
        raise PermissionError("controlled")

    monkeypatch.setattr(net.tempfile, "TemporaryFile", denied)
    monkeypatch.setattr(net, "_db", denied)

    def work():
        with net.transport_capture("market") as trace:
            assert trace.spawn_token() is None
            assert trace.subprocess_kwargs(env={"A": "B"}) == {"env": {"A": "B"}}
        return {"state": "COMPLETE"}, 0

    assert recording.run_observed(project, "workflow", work) == ({"state": "COMPLETE"}, 0)
    rows = _rows(project)
    assert rows[-1]["exit_code"] == 0 and rows[-1]["event"] == "END"
    assert (
        next(r for r in rows if r.get("kind") == "workflow.net_transport")["net_coverage"] is False
    )
    assert (
        net.read_target_net(project, DAY, TARGET, now=BASE + timedelta(days=1))["state"]
        == "UNAVAILABLE"
    )


def test_failed_pass_fd_and_bad_worker_fd_degrade_only(monkeypatch):
    from multiprocessing import reduction

    def denied(*args):
        raise PermissionError

    monkeypatch.setattr(reduction, "DupFd", denied)
    restore, args = net._SpawnToken(33, "x").__reduce__()
    with net.transport_worker(restore(*args)):
        assert not net.worker_recording_enabled()
        with net.network_wait():
            pass
    monkeypatch.setenv(net._ENV, "-1:untrusted")
    with net.transport_worker():
        assert not net.worker_recording_enabled()


def test_index_is_read_only_and_projection_damage_cannot_grant(project):
    future = BASE + timedelta(seconds=30)
    f = project / net._STORE
    assert net.read_target_net(project, DAY, TARGET, now=future)["net_seconds"] is None
    assert not f.exists()
    f.parent.mkdir(parents=True)
    f.write_bytes(b"not sqlite")
    assert (
        net.read_target_net(project, DAY, TARGET, now=future, through=future, delivered=True)[
            "within_time_budget"
        ]
        is None
    )
    assert f.read_bytes() == b"not sqlite"


def test_missing_old_run_keeps_real_upper_bound(project):
    (project / "logs/runtime" / DAY).mkdir(parents=True)
    path = project / "data/state/workflow/journal.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "runs": {
                    "a": {
                        "attempts": [
                            {
                                "started_at": BASE.isoformat(),
                                "finished_at": (BASE + timedelta(seconds=10)).isoformat(),
                                "metadata": {"invocation": [DAY, "a" * 32]},
                            }
                        ]
                    }
                }
            }
        )
    )
    end = BASE + timedelta(seconds=10)
    r = history.replay_net(project, BASE, end, now=end, delivered=True)
    assert row_value(r) == ("UNAVAILABLE", 0, 10)
    assert (
        "PERSISTENT_RUN_WITHOUT_INVOCATION" in r["evidence_gaps"]
        and r["within_time_budget"] is None
    )


def test_sealed_archive_recovers_long_carry_in_older_than_preceding_date(project, monkeypatch):
    from china_stock_sim.runtime import archive

    day = "2026-11-29"
    ident = "b" * 32
    raw = project / "logs/runtime" / day / (ident + ".jsonl")
    raw.parent.mkdir(parents=True)
    (project / "logs/runtime" / DAY).mkdir()
    start = BASE - timedelta(days=4)
    finish = BASE + timedelta(seconds=10)

    def row(sequence, event, at, **more):
        return dict(
            schema_version=1,
            task="workflow",
            invocation_id=ident,
            sequence=sequence,
            event=event,
            recorded_at=at.isoformat(),
            **more,
        )

    values = [
        row(1, "START", start),
        row(2, "STAGE_START", BASE, stage="backup.verify", stage_id="x", target_session=TARGET),
        row(3, "STAGE_END", finish, stage="backup.verify", stage_id="x", target_session=TARGET),
        row(4, "END", finish, exit_code=0, result_state="READY", result={"target_session": TARGET}),
    ]
    raw.write_text("".join(json.dumps(v) + "\n" for v in values))
    monkeypatch.setattr(archive, "_now", lambda: finish + timedelta(days=1))
    receipt = archive.archive_runtime(project, date=day)
    assert receipt["archive_path"]
    raw.unlink()
    facts = history.replay_net(
        project, BASE, finish, now=finish, sleep_coverage=(start, finish, []), target=TARGET
    )
    assert facts["evidence_counts"] == {"legacy": 1} and row_value(facts) == ("EXACT", 10, 10)
    archive_path = project / receipt["archive_path"]
    archive_path.write_bytes(archive_path.read_bytes()[:-7])
    corrupt = history.replay_net(project, BASE, finish, now=finish, target=TARGET)
    assert (
        corrupt["state"] == "UNAVAILABLE"
        and "ARCHIVE_CENSUS_UNVERIFIED" in corrupt["evidence_gaps"]
    )


def test_source_without_route_and_independent_thread_do_not_fake_network_success(
    project, monkeypatch
):
    monkeypatch.setattr(net.threading, "active_count", lambda: 2)
    result = {"target_session": TARGET, "state": "COMPLETE"}

    def work():
        marker = net.scope_round_started()
        with net.possible_transport("market"):
            time.sleep(0.002)
        with net.network_wait("disclosure"), net.local_work():
            time.sleep(0.002)
        net.scope_round_finished(marker, result)
        return result, 0

    recording.run_observed(project, "workflow", work)
    intervals = [v["net_kind"] for v in _rows(project) if v.get("kind") == "workflow.net_interval"]
    assert {"unknown", "unknown_concurrent", "local", "scope:" + TARGET} <= set(intervals)


def test_torn_numbered_ranges_never_promote_the_rest_to_local():
    stamp0 = BASE.isoformat()
    end = BASE + timedelta(seconds=2)
    other = dict(task="workflow", invocation_id="c" * 32)
    rows = [
        dict(
            other,
            event="START",
            sequence=1,
            recorded_at=stamp0,
            net_timing_contract=1,
            net_clock=clock(0),
        ),
        dict(
            other,
            event="EVENT",
            sequence=2,
            recorded_at=stamp0,
            kind="workflow.net_transport",
            net_transport_id="x",
            net_from=clock(0),
            net_to=clock(2),
            net_coverage=True,
            net_interval_count=1,
        ),
        dict(other, event="END", sequence=3, recorded_at=end.isoformat(), net_clock=clock(2)),
    ]
    lane, source, ended = history._lane(rows, clock(2)[0], [], True)
    assert (source, ended) == ("damaged", True)
    assert net.net_union([lane], BASE_US, clock(2)[0]) == (0, 2_000_000)


def test_reversed_clock_and_malformed_legacy_receipt_cannot_disappear(project):
    raw = project / "logs/runtime" / DAY / ("f" * 32 + ".jsonl")
    raw.parent.mkdir(parents=True)
    original = {
        "task": "workflow",
        "invocation_id": raw.stem,
        "sequence": 1,
        "event": "START",
        "recorded_at": BASE.isoformat(),
    }
    later = BASE + timedelta(seconds=30)
    for broken in (
        [],
        {
            **original,
            "sequence": 2,
            "event": "END",
            "recorded_at": (BASE - timedelta(seconds=1)).isoformat(),
        },
    ):
        raw.write_text(json.dumps(original) + "\n" + json.dumps(broken) + "\n")
        audit = history.replay_net(project, BASE, later, now=later, delivered=True)
        assert audit["within_time_budget"] is None and audit["upper_seconds"] == 30
        assert audit["evidence_gaps"]


def test_timing_store_rejects_symlink_ancestor(project, tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    external = tmp_path / "outside"
    external.mkdir()
    (root / "data").symlink_to(external, target_is_directory=True)
    assert recording.run_observed(root, "workflow", lambda: ({"state": "READY"}, 0)) == (
        {"state": "READY"},
        0,
    )
    assert not list(external.rglob("workflow-time*"))
    assert (
        net.read_target_net(root, DAY, TARGET, now=BASE + timedelta(seconds=1))["state"]
        == "UNAVAILABLE"
    )


def test_trusted_root_alias_resolves_like_the_recording_writer(project):
    raw = project / "logs/runtime" / DAY / ("d" * 32 + ".jsonl")
    raw.parent.mkdir(parents=True)
    end = BASE + timedelta(seconds=1)
    raw.write_text(
        "".join(
            json.dumps(
                dict(
                    task="workflow",
                    invocation_id=raw.stem,
                    sequence=seq,
                    event=event,
                    recorded_at=at.isoformat(),
                )
            )
            + "\n"
            for seq, event, at in [(1, "START", BASE), (2, "END", end)]
        )
    )
    alias = project / "alias"
    alias.symlink_to(project, target_is_directory=True)
    for path in (project, alias):
        result = history.replay_net(path, BASE, end, now=end)
        assert result["evidence_counts"] == {"legacy": 1} and result["evidence_gaps"] == []


def test_untracked_parallel_work_during_deliberate_wait_is_bounded(project, monkeypatch):
    monkeypatch.setattr(net.threading, "active_count", lambda: 2)
    result = {"target_session": TARGET, "state": "COMPLETE"}

    def work():
        marker = net.scope_round_started()
        with net.idle_wait():
            time.sleep(0.005)
        net.scope_round_finished(marker, result)
        return result, 0

    recording.run_observed(project, "workflow", work)
    intervals = [v for v in _rows(project) if v.get("net_family") == "cooldown"]
    assert len(intervals) == 1 and intervals[0]["net_kind"] == "unknown_concurrent"


def test_long_local_period_pays_measured_clock_disagreement():
    # Physical dates are from the two actual captured long intervals. No wall to CPU ratio.
    pairs = [
        ([1796305865543160, 203236788630, 287323270810], [1796306470016894, 203841260274, 287927742453]),
        ([1796307073236535, 204444478584, 288530960764], [1796309092494618, 206463725676, 290550207855]),
    ]
    for a, b in pairs:
        civil, awake, elapsed = (b[i]-a[i] for i in range(3))
        low, high = net._awake_span(a, b)
        assert 0 < low <= awake <= high <= civil
        assert low <= elapsed <= high and high - low <= 2 * abs(civil-elapsed)


def test_backward_adjustment_preserves_uncertainty_at_budget_and_once_at_split():
    a, b = clock(0), [clock(5400)[0], 5_400_006_000, 5_400_006_000]
    lane = net.bands(a, b, [])
    assert net.net_union([lane], a[0], b[0]) == (5_399_994_000, 5_400_006_000)
    same_edge = net.bands(clock(2), clock(3), [])
    low, high = net.net_union([lane, same_edge], a[0], b[0])
    assert high == 5_400_006_000 and low <= 5_400_000_000
    assert net._classify(a[0], b[0], low, high, now=BASE, delivered=True)['within_time_budget'] is None
    assert net.net_union([lane], a[0], a[0]+1_000_000)[1] == 1_006_000


def test_dislocated_clock_network_sleep_and_kernel_reset_remain_conservative():
    # A large forward wall step leaves no guaranteed local activity in a clipped window.
    assert seconds([], end_clock=[clock(20)[0], 1_000_000, 1_000_000]) == (0, 20)
    # A large backward shift cannot declare either a small upper bound or a successful budget.
    assert seconds([], end_clock=[clock(20)[0], 6_000_000_000, 6_000_000_000]) == (0, 6000)
    a, b = clock(0), [clock(3600)[0], 599_989_000, 3_599_989_000]
    low, high = net._awake_span(a, b)
    assert low <= 599_989_000 <= high <= 600_000_000
    assert net.net_union([net.bands(a, b, [('network', a, b)])], a[0], b[0]) == (0, 0)
    assert net._awake_span(a, [clock(20)[0], 40_000_000, 20_000_000]) is None


def test_rebuild_is_explicit_scoped_cas_and_preserves_original(project):
    import runpy
    from contextlib import closing

    repair = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts/rebuild_workflow_time_projection.py'))['checked_update']
    def job():
        t = net.scope_round_started()
        result = {'target_session': TARGET}
        net.scope_round_finished(t, result)
        return result, 0
    recording.run_observed(project, 'workflow', job)
    f, = project.glob('logs/runtime/*/*.jsonl')
    before = f.read_bytes()
    with closing(net._db(project, True)) as conn, conn:
        old = conn.execute('select * from calls').fetchone()
        fields = [old[k] for k in ('identity', 'start_us', 'last_us', 'ended', 'lower_us', 'upper_us', 'scope', 'ranges_sha')]
        conn.execute('update calls set summary_sha=?', (net._hash(fields),))
    assert repair(project, f.parent.name, f.stem)['state'] == 'PREVIEW'
    assert repair(project, f.parent.name, f.stem, apply=True)['state'] == 'UPDATED'
    assert repair(project, f.parent.name, f.stem, apply=True)['state'] == 'UNCHANGED'
    assert f.read_bytes() == before
    f.write_bytes(before.rsplit(b'\n', 2)[0] + b'\n')
    with pytest.raises(ValueError):
        repair(project, f.parent.name, f.stem, apply=True)
    f.write_bytes(before)
    with closing(net._db(project, True)) as conn, conn:
        conn.execute('update calls set ended=0')
    with pytest.raises(ValueError, match='complete indexed call'):
        repair(project, f.parent.name, f.stem, apply=True)



def test_conflicting_kernel_stamps_at_one_utc_point_cannot_certify_work():
    collision = [clock(10)[0], clock(12)[1], clock(12)[2]]
    spans = net.bands(clock(0), clock(20), [
        ('local', clock(0), clock(10)), ('local', collision, clock(20)),
    ])
    assert spans == [[clock(0)[0], clock(20)[0], 0, 20_000_000, 'unknown_clock']]


def test_clock_reversal_inside_network_call_preserves_whole_awake_upper(project):
    from types import SimpleNamespace

    start = clock(0)
    end = [clock(5300)[0], *clock(5500)[1:]]
    before = clock(3100)
    after = [clock(3000)[0], *clock(3110)[1:]]
    route = [
        {"event": "START", "net_timing_contract": 1, "net_clock": start},
        {"event": "EVENT", "kind": "workflow.net_transport", "net_from": before,
         "net_to": after, "net_transport_id": "route", "net_coverage": True,
         "net_interval_count": 1},
        {"event": "EVENT", "kind": "workflow.net_ranges", "net_transport_id": "route",
         "net_ranges": [[before, after]], "net_offset": 0},
        {"event": "END", "net_clock": end},
    ]
    name = "e" * 32
    for i, (row, t) in enumerate(zip(route, (0, 3111, 3111, 5300)), 1):
        row.update(task="workflow", invocation_id=name, sequence=i,
                   recorded_at=(BASE + timedelta(seconds=t)).isoformat())

    lower, upper = 0, 5_500_000_000
    spans = net.bands(start, end, [("network", before, after)])
    assert net.net_union([spans], start[0], end[0], target=TARGET) == (lower, upper)
    raw, mode, closed = history._lane(route, end[0], [], False)
    assert (mode, closed) == ("damaged", True)
    assert net.net_union([raw], start[0], end[0], target=TARGET) == (lower, upper)
    recording_stub = SimpleNamespace(root=project, invocation_id=name, dropped=0)
    tracker = net._Tracker(recording_stub, start)
    tracker._append("network", before, after)
    tracker.save(end, True)
    finish = BASE + timedelta(seconds=5300)
    online = net.read_target_net(project, DAY, TARGET, now=finish, through=finish,
                                 delivered=True, start=BASE)
    assert (online["lower_seconds"], online["upper_seconds"]) == (0, 5500)
    assert online["within_time_budget"] is None


@pytest.mark.parametrize("archived_only", [False, True])
def test_query_calendar_uses_recorded_local_midnight_with_utc_bounds(project, monkeypatch, archived_only):
    from china_stock_sim.runtime import archive

    start = datetime.fromisoformat("2026-12-03T23:59:55+08:00")
    end = start + timedelta(seconds=20)
    monkeypatch.setattr(archive, "_now", lambda: end + timedelta(days=1))
    paths = []
    for i, t in enumerate((start, start + timedelta(seconds=10)), 1):
        name = f"{i:032x}"
        p = project / "logs/runtime" / t.date().isoformat() / (name + ".jsonl")
        p.parent.mkdir(parents=True)
        finished = t + timedelta(seconds=8)
        row = dict(schema_version=1, task="workflow", invocation_id=name)
        rows = [
            dict(row, sequence=1, event="START", recorded_at=t.isoformat(),
                 identity={"state":"UNAVAILABLE"}, net_timing_contract=1, net_clock=[net._us(t), 0, 0]),
            dict(row, sequence=2, event="END", recorded_at=finished.isoformat(),
                 result_state="COMPLETE", exit_code=0, dropped_events=0,
                 net_clock=[net._us(finished), 8_000_000, 8_000_000]),
        ]
        p.write_text("".join(json.dumps(r) + "\n" for r in rows))
        paths.append(p)
        if archived_only:
            archived = archive.archive_runtime(project, date=t.date().isoformat())
            assert archived.get("archive_path"), archived
            p.unlink()
    tz = timezone.utc
    for a, b in ((start,end),(start.astimezone(tz),end.astimezone(tz))):
        raw = history.replay_net(project,a,b,now=b+timedelta(seconds=1))
        assert not raw["evidence_gaps"] and raw["evidence_counts"] == {"timed":2}
        assert raw["net_seconds"] == 16
    # Once rebooted after local midnight the preceding day's open call is excluded.
    second = start + timedelta(seconds=9)
    live, retained, issues = history._sources(
        project, second.astimezone(tz), end.astimezone(tz),
        [(second.astimezone(tz), second.astimezone(tz))],
    )
    assert not issues and live.keys() | retained.keys() == {str(paths[1].relative_to(project))}
