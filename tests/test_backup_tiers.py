import json
from datetime import datetime
from time import monotonic

import pytest
from test_backup_checkpoint_links import book_with_originals, capture, finish
from test_execution_decision_audit import execution_book, freeze, strategy_request
from test_ledger_backup_objects import add_record, object_book

from china_stock_sim.application.workflow import WorkflowApplication
from china_stock_sim.ledger import backup_delta
from china_stock_sim.ledger import backup_verification as v

assert book_with_originals and object_book and execution_book


def test_weekly_does_not_take_daily_receipt_and_restores(book_with_originals):
    book = book_with_originals
    bid = capture(book, "weekly")
    assert finish(book, bid)["state"] == "COMPLETE"
    assert book.verify_backup(bid)["state"] == "READY"

    def drill(seconds):
        return book.weekly_backup_check(bid, week="2026-W50", budget_seconds=seconds)

    first = drill(0)
    assert first["state"] == "WAITING", first
    result = drill(60)
    assert result["state"] == "COMPLETE", result
    assert result["restored"] == "RESTORED"
    assert result["verification_progress"]["resumed"]
    assert result["verification_progress"]["units_this_call"] > 0
    path = book.root / "data/backups/ledger" / bid / "ledger.sqlite3"
    path.write_bytes(b"damaged")
    assert drill(60)["state"] == "INTEGRITY_ERROR"


def test_weekly_sleep_in_restore_yields_before_next_file(book_with_originals, monkeypatch):
    from china_stock_sim.ledger import maintenance

    book = book_with_originals
    bid = capture(book, "weekly-suspended")
    assert finish(book, bid)["state"] == "COMPLETE"
    copied = []
    original = maintenance.shutil.copyfile

    def sleep_after_copy(source, target, **options):
        result = original(source, target, **options)
        copied.append(target)
        return result

    def clock():
        return 120.0 if copied else 0.0

    with monkeypatch.context() as patch:
        patch.setattr(maintenance.shutil, "copyfile", sleep_after_copy)
        patch.setattr(maintenance, "wall_time", clock)
        patch.setattr(v, "wall_time", clock)
        check = book.weekly_backup_check(bid, week="2026-W51", budget_seconds=60)
    assert check["state"] == "WAITING" and check["verification_phase"] == "restore"
    assert len(copied) == 1 and not copied[0].exists()
    retry = book.weekly_backup_check(bid, week="2026-W51", budget_seconds=60)
    assert retry["state"] == "COMPLETE"
    assert retry["verification_progress"]["resumed"]


def test_daily_index_recovers_across_new_capture(execution_book):
    book = execution_book
    request, _ = strategy_request(book, nested=True)
    freeze(book, request)
    old = capture(book, "first")
    result = finish(book, old)
    assert result["state"] == "COMPLETE", result.get("evidence", {}).get("issues")
    add_record(book, {"note": "incremental"}, identity="extra")
    new = capture(book, "next")
    result = finish(book, new)
    assert result["state"] == "COMPLETE"
    assert result["verification_progress"]["daily_units_reused"] >= 2
    assert book.verify_backup(new)["state"] == "READY"
    path = v._progress_path(book.root, backup_delta._NAME)
    path.write_bytes(b"bad")
    third = finish(book, capture(book, "third"))
    assert third["state"] == "COMPLETE" and not third["verification_progress"].get(
        "daily_units_reused"
    )


def test_drill_runs_once_and_yields_to_finance(object_book, monkeypatch):
    book = object_book
    now = datetime.fromisoformat("2026-12-19T12:00:00+08:00")
    app = WorkflowApplication(book.settings, ledger=book, clock=lambda: now, test_mode=True)
    app.scheduled = True
    app.observing = True
    app.run_id = "weekly"
    app.steps = []
    app.deadline = monotonic() + 600
    app.continuation_units = []
    app.evening_finance_pending = False
    app.journal.start(app.run_id, now=now)
    app._target_archive_scope = lambda _: {"expected_captures": {"one": {}}}
    app._pending_target_archives = lambda _: []
    app._schedule = lambda: {}
    app._backup_budget = lambda: 120
    busy = [True]
    app._finance_can_advance = lambda *_: busy[0]
    calls = []

    def weekly(bid, **kw):
        calls.append(bid)
        return {"state": "COMPLETE", "backup_id": bid}

    monkeypatch.setattr(book, "weekly_backup_check", weekly)
    result = {"state": "COMPLETE", "session": "2026-12-18"}
    app._weekly_drill(result)
    assert calls == []
    busy[0] = False
    app._weekly_drill(result)
    app._weekly_drill(result)
    assert calls == ["one"]


def test_graph_delta_removal_and_corrupt_evidence(book_with_originals):
    import sqlite3

    book = book_with_originals
    first = finish(book, capture(book, "before-append"))
    assert first["state"] == "COMPLETE"
    add_record(book, {"new": True}, identity="added")
    second = finish(book, capture(book, "after-append"))
    assert second["verification_progress"]["daily_rows_reused"] > 0
    assert {i["path"] for i in first["evidence"]["files"]} == {
        i["path"] for i in second["evidence"]["files"]
    }
    with sqlite3.connect(book.settings.database) as db:
        db.execute("DELETE FROM job_runs WHERE id='0'")
    third = finish(book, capture(book, "after-removal"))
    assert not third["verification_progress"].get("daily_rows_reused")
    assert len(third["evidence"]["files"]) == len(first["evidence"]["files"]) - 1
    item = next(i for i in third["evidence"]["files"] if i.get("kind") == "evidence_object")
    (book.root / item["path"]).unlink()
    (book.root / item["path"]).write_bytes(b"bad")
    failed = finish(book, capture(book, "after-damage"))
    assert failed["state"] == "PARTIAL" and failed["evidence"]["issues"]


def test_market_drill_and_changed_index(object_book):
    from test_market_evidence_manifest import source

    from china_stock_sim.market.service import MarketDataService

    book = object_book
    book.market = MarketDataService(book.root)
    repo = book.market.repository
    ids = repo.put("calendar", [{"date": "2026-10-28", "is_trading_day": True}], source(rows=[]))
    snap = repo.freeze({"as_of": "2026-10-28"}, ids)
    add_record(book, {"snapshot_id": snap["snapshot_id"]})
    assert finish(book, capture(book, "market1"))["state"] == "COMPLETE"
    bid = capture(book, "market2")
    second = finish(book, bid)
    assert second["verification_progress"]["daily_exports_reused"] == 1
    result = book.weekly_backup_check(bid, week="2026-W51", budget_seconds=60)
    assert result["state"] == "COMPLETE" and result["market_archive_required"]
    assert result["restored"] == "RESTORED_AUDIT_PARTIAL"
    repo.put("calendar", [{"date": "2026-10-29", "is_trading_day": True}], source(rows=[]))
    third = finish(book, capture(book, "market3"))
    assert not third["verification_progress"].get("daily_exports_reused")


def test_direct_observation_groups_survive_insert_resume_and_index_change(object_book, monkeypatch):
    from datetime import date, timedelta

    from test_market_evidence_manifest import source

    from china_stock_sim.market.service import MarketDataService

    book = object_book
    book.market = MarketDataService(book.root)
    repo = book.market.repository
    rows = [
        {"date": (date(2017, 1, 1) + timedelta(days=i)).isoformat(), "is_trading_day": True}
        for i in range(2050)
    ]
    ids = sorted(repo.put("calendar", rows, source(rows=rows)))
    add_record(book, {"observation_ids": ids[1:]}, "first")
    first = finish(book, capture(book, "first"))
    assert first["state"] == "COMPLETE"

    # A value before every previous ID would shift all sorted chunks.
    add_record(book, {"observation_ids": [ids[0], ids[4]]}, "additional")
    second = capture(book, "second")
    original = v.Progress.unit

    def pause(progress, key, action):
        if key.startswith("export:") and progress.changed_dependencies.get("daily_exports_reused"):
            raise v.Paused
        return original(progress, key, action)

    with monkeypatch.context() as patch:
        patch.setattr(v.Progress, "unit", pause)
        partial = finish(book, second)
        assert partial["state"] == "WAITING"
        assert partial["verification_progress"]["daily_exports_reused"] == 1
    result = finish(book, second)
    assert result["state"] == "COMPLETE"
    assert result["verification_progress"]["resumed"]
    assert result["verification_progress"]["daily_exports_reused"] == 1
    exports = result["evidence"]["market_snapshots"]
    assert sorted(len(b["observation_ids"]) for b in exports) == [2, 1024, 1024]
    assert sorted(x for b in exports for x in b["observation_ids"]) == ids
    assert book.verify_backup(second)["state"] == "READY"

    # Previously grouped IDs remain a hint only, even with a complete group.
    with repo.connection(write=True) as db:
        db.execute("DELETE FROM observations WHERE id=?", (ids[1],))
    failed = finish(book, capture(book, "changed-index"))
    assert failed["state"] == "PARTIAL"
    assert failed["evidence"]["issues"][0]["kind"] == "MARKET_EVIDENCE_UNAVAILABLE"


def test_direct_groups_ignore_deleted_indirect_duplicate_and_conflicting_hints():
    from types import SimpleNamespace

    from china_stock_sim.ledger.kernel import digest

    def hint(ids):
        return "export:" + digest([[], ids])

    def direct(ids):
        return {"observation_ids": ids, "snapshot_ids": []}

    progress = SimpleNamespace(
        data={"results": {hint(["b", "d"]): direct(["b", "d"])}},
        market_seed=(
            None,
            {
                hint(["a", "b"]): direct(["a", "b"]),
                hint(["a", "a"]): direct(["a", "a"]),
                hint(["a", "z"]): direct(["a", "z"]),
                hint(["c", "e"]): {**direct(["c", "e"]), "snapshot_ids": ["snap"]},
                hint(["a", "c"]): direct(["a", "e"]),
            },
        ),
    )
    assert backup_delta.observation_batches(progress, list("abcde"), 2) == [
        ["b", "d"],
        ["a", "c"],
        ["e"],
    ]


@pytest.mark.parametrize("damage", [False, True])
def test_resumed_capture_can_recheck_against_verified_peer(execution_book, monkeypatch, damage):
    from test_backup_checkpoint_links import limit_new_copies

    from china_stock_sim.ledger.backup_checkpoint_links import PendingCheckpointLinks

    book = execution_book
    request, _ = strategy_request(book, nested=True)
    freeze(book, request)
    earlier = capture(book, "interrupted")
    later = capture(book, "later")
    with monkeypatch.context() as patch:
        limit_new_copies(patch, {earlier: 0})
        assert finish(book, earlier)["state"] == "WAITING"
        patch.setattr(PendingCheckpointLinks, "publish", lambda *_: None)
        assert finish(book, later)["state"] == "COMPLETE"
    if damage:
        path = book.root / request["decision_ref"]["decision_core"]["path"]
        path.unlink()
        path.write_text("{}")
        with pytest.raises(ValueError, match="备份策略关系与原件不一致"):
            finish(book, earlier)
        assert not (book.root / "data/backups/ledger" / earlier / "manifest.json").exists()
        return
    resumed = finish(book, earlier)
    assert resumed["state"] == "COMPLETE"
    progress = resumed["verification_progress"]
    assert progress["invalidation"] == "BACKUP_DEPENDENCIES_RECHECKING"
    assert progress["daily_units_reused"] >= 2
    assert book.verify_backup(earlier)["state"] == "READY"


def test_changed_plan_must_not_use_old_binding(execution_book):
    import sqlite3

    book = execution_book
    request, _ = strategy_request(book, nested=True)
    freeze(book, request)
    assert finish(book, capture(book, "original-plan"))["state"] == "COMPLETE"
    with sqlite3.connect(book.settings.database) as db:
        db.execute("DELETE FROM plans WHERE account_id='LLM'")
    with pytest.raises(ValueError):
        finish(book, capture(book, "plan-missing"))


def test_weekly_retention_only_after_drill_and_excludes_protected(object_book, monkeypatch):
    import hashlib
    from datetime import timedelta

    book = object_book
    start = datetime.fromisoformat("2026-12-01T10:00:00+08:00")
    points = []
    verified = {}
    for n in range(32):
        book.clock = lambda n=n: start + timedelta(minutes=n)
        bid = capture(book, "rotation-" + str(n))
        result = finish(book, bid)
        assert result["state"] == "COMPLETE"
        points.append(bid)
        verified[bid] = hashlib.sha256((book.root / result["manifest"]).read_bytes()).hexdigest()
    folder = book.root / "data/backups/ledger"
    assert all((folder / key).exists() for key in points)
    newest = points[-1]
    ordered = sorted(
        points,
        key=lambda k: (json.loads((folder / k / "capture.json").read_bytes())["created_at"], k),
    )
    protected = ordered[0]
    # Sleep after opening an expired point, immediately before removal.
    original = v._archive_header
    now = [0.0]

    def sleep_during_header(service, identity):
        result = original(service, identity)
        if identity != newest:
            now[0] = 120.0
        return result

    with monkeypatch.context() as patch:
        from china_stock_sim.ledger import maintenance

        patch.setattr(v, "_archive_header", sleep_during_header)
        patch.setattr(v, "wall_time", lambda: now[0])
        patch.setattr(maintenance, "wall_time", lambda: now[0])
        crossed = book.weekly_backup_check(
            newest, week="2026-W51", budget_seconds=60, verified=verified, protected={protected}
        )
    assert crossed["state"] == "COMPLETE" and crossed["removed"] == 0
    assert now[0] == 120.0 and all((folder / key).exists() for key in points)
    check = book.weekly_backup_check(
        newest, week="2026-W52", budget_seconds=60, verified=verified, protected={protected}
    )
    assert check["state"] == "COMPLETE" and check["removed"] == 1
    assert (
        (folder / protected).exists()
        and (folder / newest).exists()
        and not (folder / ordered[1]).exists()
    )
    assert book.verify_backup(newest)["state"] == "READY"
