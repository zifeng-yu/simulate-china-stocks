import json

from china_stock_sim.runtime import protection_listing
from china_stock_sim.runtime.protection import protection_inventory


def test_small_file_allowance_finishes_after_restart_and_detects_new_files(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    group = docs / "history"
    group.mkdir()
    for number in range(9):
        (group / f"record-{number}.md").write_text(f"entry {number}")
    initial = {}
    for attempt in range(20):
        names, counters = protection_listing.advance(tmp_path, initial, 2)
        assert counters["entries_checked"] <= 2
        initial = json.loads(json.dumps(initial))
        if names is not None:
            break
    assert attempt >= 4 and len(names) == 9
    assert protection_listing.current(tmp_path, initial)
    (group / "new.md").write_text("new evidence")
    assert not protection_listing.current(tmp_path, initial)
    for _ in range(6):
        names, _ = protection_listing.advance(tmp_path, initial, 2)
        if names is not None:
            break
    assert len(names) == 10 and "docs/history/new.md" in names
    _, unchanged = protection_listing.advance(tmp_path, initial, 2)
    assert unchanged == {"changed": False, "entries_checked": 0, "pending_directories": 0}


def test_protection_inventory_never_releases_deletion_during_incomplete_enumeration(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    ident = "a" * 32
    relative = f"logs/runtime/2026-12-02/{ident}.jsonl"
    ref = tmp_path / relative
    ref.parent.mkdir(parents=True)
    ref.write_bytes(b"reference contents")
    for number in range(7):
        (docs / f"ref-{number}.md").write_text(relative if number == 6 else str(number))
    for i in range(15):
        actual = protection_inventory(tmp_path, max_scan_files=2, max_scan_bytes=4194304)
        if actual["state"] == "READY":
            break
        assert actual["reference_inventory_complete"] is False
    assert i >= 3 and actual["state"] == "READY"
    assert [r["path"] for r in actual["protected_references"]] == [relative]
