"""Operational PID sampling and safe event read-back, isolated from the operating ledger."""

import json
import os
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest
from test_runtime_archive import DAY, INVOCATION, archive_root, identity_root

from china_stock_sim.runtime import archive, history, recording
from china_stock_sim.runtime import ledger_lock_observation as obs

assert archive_root and identity_root


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin POSIX flock layout")
def test_real_rollback_reader_and_writer_ownership_survives_helper(tmp_path):
    path = tmp_path / "ledger.sqlite3"

    def observe():
        command = [
            sys.executable, "-I", "-S", "-B", obs.__file__, str(tmp_path), str(path), str(os.getpid())
        ]
        return json.loads(subprocess.check_output(command, timeout=2))

    with sqlite3.connect(path) as setup:
        setup.execute("CREATE TABLE sample(i INTEGER)")
    setup.close()
    program = (
        "import sqlite3,sys;d=sqlite3.connect(sys.argv[1]);d.execute('begin');"
        "d.execute('select * from sample').fetchall();print('ready',flush=True);input();d.close()"
    )
    with subprocess.Popen(
        [sys.executable, "-I", "-S", "-B", "-c", program, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as reader:
        assert reader.stdout.readline().strip() == "ready"
        only = observe()
        assert only == {
            "state": "OBSERVED",
            "shared": {"pid": reader.pid, "mode": "READ", "role": "UNKNOWN"},
        }
        with sqlite3.connect(path, timeout=0) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("INSERT INTO sample VALUES (1)")
            with pytest.raises(sqlite3.OperationalError):
                writer.commit()
            result = obs.safe_observation(observe())
            assert result["state"] == "OBSERVED"
            assert result["reserved"] == {
                "pid": os.getpid(),
                "role": "THIS_WRITER",
                "mode": "WRITE",
            }
            assert result["shared"]["pid"] in {reader.pid, os.getpid()}
            challenger = sqlite3.connect(path, timeout=0)
            try:
                with pytest.raises(sqlite3.OperationalError):
                    challenger.execute("BEGIN IMMEDIATE")
            finally:
                challenger.close()
            reader.stdin.write("\n")
            reader.stdin.flush()
            reader.wait(timeout=2)
            writer.commit()
        writer.close()
    with sqlite3.connect(path) as check:
        assert check.execute("SELECT i FROM sample").fetchall() == [(1,)]
    check.close()


def test_observation_rejects_bad_enums_and_pid_and_never_treats_unknown_as_holder():
    for value in (
        None,
        {},
        {"state": []},
        {"state": "OBSERVED"},
        {"state": "OBSERVED", "shared": {"mode": "READ", "pid": True, "role": "UNKNOWN"}},
        {"state": "OBSERVED", "shared": {"mode": "READ", "pid": 45, "role": []}},
    ):
        assert obs.safe_observation(value) == {}
    assert obs.safe_observation({"state": "NO_LOCK_SEEN", "path": "private"}) == {
        "state": "NO_LOCK_SEEN"
    }


def test_birth_bound_service_or_unknown(tmp_path, monkeypatch):
    folder = tmp_path / "data/state/runtime-observation"
    folder.mkdir(parents=True)
    (folder / "homepage.json").write_text(
        json.dumps({"items": [{"pid": 222, "birth": "original birth", "start": "time"}]})
    )
    monkeypatch.setattr(obs, "_identity", lambda pid: (1, "original birth"))
    assert obs._role(tmp_path, 222, 10) == "HOMEPAGE"
    monkeypatch.setattr(obs, "_identity", lambda pid: (1, "another birth"))
    assert obs._role(tmp_path, 222, 10) == "UNKNOWN"


@pytest.mark.parametrize("budget", [0, 0.2])
def test_prepare_lock_sample_survives_original_live_and_archive(archive_root, monkeypatch, budget):
    sampled = DAY + "T23:59:00+08:00"
    monkeypatch.setattr(recording, "_now", lambda: sampled)
    settings = SimpleNamespace(
        root=archive_root, database=archive_root / "data/state/ledger.sqlite3"
    )
    fields = {
        "state": "OBSERVED",
        "shared": {"pid": 42, "role": "UNKNOWN", "mode": "READ", "args": "private-value"},
        "reserved": {"pid": 50, "role": "THIS_WRITER", "mode": "WRITE"},
    }
    received = []

    def work():
        with monkeypatch.context() as local:
            local.setattr(obs.sys, "platform", "darwin")

            def fake(*args, **kwargs):
                received.append(args)
                return SimpleNamespace(returncode=0, stdout=json.dumps(fields).encode())

            local.setattr(obs.subprocess, "run", fake)
            obs.observe_prepare_lock(
                settings, "LLM", "2026-11-02", "strategy:abc", budget_seconds=budget
            )
        return {"state": "COMPLETE"}, 0

    assert recording.run_observed(archive_root, "workflow", work)[1] == 0
    assert len(received) == int(bool(budget))
    (log,) = [
        p for p in (archive_root / "logs/runtime" / DAY).glob("*.jsonl") if p.stem != INVOCATION
    ]
    raw = [json.loads(line) for line in log.read_text().splitlines()]
    live = history.query_history(archive_root, date=DAY, invocation_id=log.stem, event_after=0)[
        "records"
    ][0]
    saved = archive.archive_runtime(archive_root, date=DAY)
    assert archive.verify_archive(archive_root, saved["archive_path"])["state"] == "READY"
    log.unlink()
    archived = history.query_history(
        archive_root, archive=saved["archive_path"], invocation_id=log.stem, event_after=0
    )["records"][0]
    for rows in (raw, live["events"], archived["events"]):
        (row,) = [x for x in rows if x.get("kind") == "ledger.prepare_commit"]
        assert row["operation_id"] == "strategy:abc" and row["attempt_number"] == 1
        assert row["lock_observation"] == (
            obs.safe_observation(fields) if budget else {"state": "BUDGET_EXHAUSTED"}
        )
        assert "private-value" not in str(row)
    assert live["evidence_defect_count"] == archived["evidence_defect_count"] == 0


def test_observed_event_requires_valid_lock_payload_but_old_wait_has_its_own_contract():
    fields = {
        "event": "EVENT",
        "account_id": "LLM",
        "operation_id": "strategy:abc",
        "target_session": "2026-11-02",
        "state": "OBSERVED",
        "reason": "SQLITE_PREPARE_LOCK_SAMPLE",
        "attempt_number": 1,
        "elapsed_ms": 12,
    }
    assert history._missing_fields("ledger.prepare_commit", fields) == ["lock_observation"]
    assert history._missing_fields("ledger.prepare_commit", {**fields, "state": "WAITING"}) == []


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin POSIX flock layout")
def test_wal_header_and_synthetic_file_do_not_claim_absence_of_conflict(tmp_path):
    p = tmp_path / "ledger.sqlite3"
    p.write_bytes(b"other file")
    assert obs._sample(tmp_path, p, os.getpid()) == {"state": "UNSUPPORTED"}
    p.unlink()
    with sqlite3.connect(p) as db:
        assert db.execute("pragma journal_mode=wal").fetchone() == ("wal",)
        db.execute("create table entry(i)")
        assert obs._sample(tmp_path, p, os.getpid()) == {"state": "UNSUPPORTED"}
    db.close()
