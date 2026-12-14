"""Production scheduling gates and independently resumable capture units."""

import os
import shutil
import sqlite3
from collections import Counter
from datetime import datetime, timedelta
from time import monotonic
from types import SimpleNamespace

import pytest
from test_ledger_backup_objects import add_record, object_book

from china_stock_sim.application.workflow import WorkflowApplication
from china_stock_sim.application.workflow_due import WorkflowDueReuse
from china_stock_sim.common import evidence_objects
from china_stock_sim.ledger import (
    archive_rules,
    backup_verification,
    decision_evidence,
    maintenance,
)
from china_stock_sim.ledger.kernel import digest

assert object_book


def test_terminal_certificates_only_recheck_changed_accounts(object_book, monkeypatch):
    book = object_book
    now = [datetime.fromisoformat("2026-11-03T12:00:00+08:00")]
    app = WorkflowApplication(book.settings, ledger=book, clock=lambda: now[0], test_mode=True)
    app.scheduled, app.run_id = True, "archive-test"
    app.due_reuse = WorkflowDueReuse(app)
    app.settings.raw["strategy_four"] = {"enabled": True, "account_id": "S4"}
    app.settings.report.parent.mkdir(parents=True, exist_ok=True)
    app.settings.report.write_text("published")
    day, target = "2026-11-02", "2026-11-03"
    app._schedule = lambda: {"completed_session": day, "planning_target": target}
    guard = {
        "db": [1],
        "wal": None,
        "validator": "source",
        "cursor": {
            "cutoff": now[0].isoformat(),
            "identity": [1, 2],
            "generation": "g",
            "sequence": 9,
        },
    }
    app._collection_guard = lambda: guard
    revisions = Counter()
    app.ledger.revision_state = lambda a: {
        "account_revision": revisions[a],
        "report_pending": False,
        "settled_through": day,
        "valued_through": day,
        "restate_from": None,
    }
    visited = []
    app.ledger.frozen_plan_receipt = lambda a, **_: (
        visited.append(a)
        or {"state": "ABSENT" if a == "S4" else "READY", "plan_id": None if a == "S4" else a}
    )
    app.ledger.get_plan_header = lambda a, **_: None if a == "S4" else {"plan_id": a}
    app.ledger.no_plan_status = lambda a, t: {"reason": "MISSED_CUTOFF"}
    visible = []
    app.market = SimpleNamespace(statement_changes=lambda *args, **kw: {"changes": visible})
    app.due_reuse.confirmed_empty = lambda *args: True

    def check():
        return app._archive_inputs_current(guard, day, target, ["S1", "LLM"])

    assert check() and visited == ["S1", "LLM", "S4"]
    visited.clear()
    assert check() and not visited
    saved_key = "archive-finance:" + day + ":" + target
    broken = app.journal.get_task(saved_key)["result"]
    broken["LLM"]["confirmed_at"] = "damaged"
    app.journal.save_task(saved_key, now=now[0], state="COMPLETE", result=broken)
    assert check() and visited == ["LLM"]
    visited.clear()
    revisions["LLM"] += 1
    assert check() and visited == ["LLM"]
    visited.clear()
    visible.append(("prices", "SH600000", day))
    assert not check() and not visited
    visible.clear()
    now[0] += timedelta(minutes=30)
    assert not check()
    guard["cursor"]["cutoff"] = now[0].isoformat()
    assert check() and visited == ["S1", "LLM", "S4"]


def test_checkpoint_rule_changes_and_legacy_handoff(tmp_path):
    key, other = digest("unit"), digest("next")
    rules = archive_rules.creation_rules()
    old = {"capture": "c", "archive": "a", "validator": archive_rules.PRIOR_VALIDATOR}
    dest = {"capture": "c", "archive": "a", "rules": rules}
    progress = backup_verification.Progress(tmp_path, "test-archive", monotonic() + 60, old)
    progress.unit("strategy:" + key, lambda: True)
    progress.save()
    new = backup_verification.Progress(tmp_path, "test-archive", monotonic() + 60, dest)
    # A legacy combined strategy unit covers both the original and the binding.
    # New release rules make an affected historical unit cold; identical
    # verified groups can still be reused under the old envelope.
    unchanged = all(rules[k]==archive_rules.PRIOR_ARCHIVE_RULES[k] for k in ('original','binding'))
    assert new.resumed
    assert new.invalidation == (None if rules==archive_rules.PRIOR_ARCHIVE_RULES else 'ARCHIVE_RULES_CHANGED')
    called=[]
    new.unit("original:" + key, lambda:called.append(key) or True)
    assert bool(called) is not unchanged
    new.unit("binding:" + other, lambda: True)
    new.save()
    changed = {**dest, "rules": {**rules, "binding": "different"}}
    later = backup_verification.Progress(tmp_path, "test-archive", monotonic() + 60, changed)
    assert later.resumed and later.invalidation == "ARCHIVE_RULES_CHANGED"
    later.unit("original:" + key, lambda: pytest.fail("unaffected original repeated"))
    assert later.unit("binding:" + other, lambda: True)
    assert later.units_this_call == 1 and later.reused == 1
    different = backup_verification.Progress(
        tmp_path, "test-archive", monotonic() + 60, {**dest, "archive": "b"}
    )
    assert not different.resumed and not different.data["results"]


def test_four_distinct_captures_restore_own_database(object_book, tmp_path):
    book = object_book
    ids = []
    shared = evidence_objects.put_blob(book.root, b"common immutable evidence")
    for i in range(4):
        add_record(book, {"original_record_ref": shared}, "history-" + str(i))
        identity = "daily-workflow-" + digest(["fixture", i])
        versions = [
            [
                a.id,
                book.revision_state(a.id)["account_revision"],
                book.revision_state(a.id)["report_revision"],
            ]
            for a in book.settings.accounts
        ]
        assert book.capture_workflow_backup(identity, sorted(versions))["state"] == "READY"
        ids.append(identity)
    assert len(book.pending_workflow_backups()) == 4
    for i in (3, 0, 1, 2):
        identity = ids[i]
        assert (
            book.finish_workflow_backup(identity, deadline=monotonic() + 60)["state"] == "COMPLETE"
        )
        assert book.verify_backup(identity)["state"] == "READY"
        restored = tmp_path / ("restored-" + str(i))
        book.restore_backup(identity, restored)
        from china_stock_sim.config import load_settings

        with sqlite3.connect(load_settings(restored).database) as db:
            assert (
                db.execute("SELECT count(*) FROM job_runs WHERE id LIKE 'history-%'").fetchone()[0]
                == i + 1
            )
    assert not book.pending_workflow_backups()


def test_large_immutable_bytes_are_shared_but_each_copy_is_verified(object_book, monkeypatch):
    root = object_book.root
    src = root / "data/plans/guarded-large-source"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(os.urandom(1024 * 1024))
    item = {"path": str(src.relative_to(root)), "sha256": maintenance.file_hash(src)}
    calls = Counter()
    original = maintenance.file_hash

    def count(path):
        calls[path] += 1
        return original(path)

    monkeypatch.setattr(maintenance, "file_hash", count)
    with decision_evidence.verification_scope(root, persist=True):
        for name in ("first", "second"):
            folder = root / "data/backups/ledger" / name / "evidence"
            maintenance._copy_evidence(root, folder, item)
            assert calls[folder / item["path"]] == 1
        assert calls[src] == 1
        with src.open("r+b") as f:
            f.write(b"bad")
        with pytest.raises(ValueError):
            maintenance._copy_evidence(root, root / "data/backups/ledger/third/evidence", item)


def test_actual_source_changes_invalidate_only_relevant_capture_work(tmp_path, monkeypatch):
    package = tmp_path / "china_stock_sim"
    shutil.copytree(archive_rules.PACKAGE, package, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(archive_rules, "PACKAGE", package)
    first = archive_rules.creation_rules()
    workflow = package / "application/workflow.py"
    workflow.write_text(workflow.read_text() + "\n# scheduler release\n")
    assert archive_rules.creation_rules() == first
    writer = package / "ledger/maintenance.py"
    writer.write_text(
        writer.read_text().replace(
            "source = owned_regular(root, item['path'])",
            "source = owned_regular(root, str(item['path']))",
            1,
        )
    )
    after_copy = archive_rules.creation_rules()
    assert {key for key in first if first[key] != after_copy[key]} == {"copy"}
    verifier = package / "ledger/backup_verification.py"
    verifier.write_text(
        verifier.read_text().replace(
            "def validate_attempt(row):",
            "def validate_attempt(row):\n        assert row is not None",
            1,
        )
    )
    after_binding = archive_rules.creation_rules()
    assert {key for key in first if after_binding[key] != after_copy[key]} == {"binding"}


@pytest.mark.parametrize("before", ["08:59:55", "16:59:55", "18:09:55", "18:59:55", "23:59:55"])
def test_archive_slice_ends_at_next_business_boundary(object_book, before):
    object_book.settings.raw['schedule'].update(quiet_start='17:00', quiet_end='19:00')
    now = datetime.fromisoformat("2026-11-03T" + before + "+08:00")
    app = WorkflowApplication(
        object_book.settings, ledger=object_book, clock=lambda: now, test_mode=True
    )
    app.scheduled = True
    app.deadline = monotonic() + 120
    assert 0 < app._backup_budget() <= 5


def test_evidence_change_keeps_independent_validated_units(object_book):
    from china_stock_sim.ledger.evidence import document
    from china_stock_sim.ledger.kernel import EvidenceChanged

    root = object_book.root
    first = document(root, "test", {"evidence": "first"})
    second = document(root, "test", {"evidence": "other"})
    name = "create-regression"
    binding = {"capture": "c", "archive": "b", "rules": archive_rules.creation_rules()}
    p = backup_verification.Progress(root, name, monotonic() + 60, binding)

    def validate(ref):
        decision_evidence.read_business_document(root, ref)
        return True

    rows = [
        "format:" + digest("row"),
        "original:" + digest("original"),
        "binding:" + digest("binding"),
    ]
    p.unit(rows[0], lambda: True)
    p.unit(rows[1], lambda: validate(first))
    p.unit(rows[2], lambda: validate(second))
    p.save()
    p.wait_for_stable_evidence(EvidenceChanged(first["path"]))
    resumed = backup_verification.Progress(root, name, monotonic() + 60, binding)
    assert set(resumed.data["results"]) == {rows[0], rows[2]}
    assert resumed.unit(rows[2], lambda: pytest.fail("unchanged binding repeated"))
    assert resumed.unit(rows[1], lambda: validate(first))
    assert resumed.reused == 1 and resumed.units_this_call == 1


def test_frozen_read_cache_hit_binds_its_own_stamp(object_book):
    from china_stock_sim.ledger.document_objects import file_identity
    from china_stock_sim.ledger.evidence import document

    root = object_book.root
    ref = document(root, "frozen", {"plan": "test"})
    _, info = decision_evidence.read_business_document(root, ref)
    key = (str(root.resolve()), ref["path"], ref["content_hash"])
    stamp = file_identity(root / ref["path"])
    decision_evidence._DOCUMENT_STAMPS[key] = [*stamp[:-1], stamp[-1] - 1]
    _, again = decision_evidence.read_business_document(root, ref)
    assert info == again and decision_evidence._DOCUMENT_STAMPS[key] == stamp
    decision_evidence.remember_validation(root, "test-stamp", digest("unit"), [again])
    assert decision_evidence.cached_validation(root, "test-stamp", digest("unit"))


@pytest.mark.parametrize("changed,proof_missing,expected", [(True, False, False), (False, True, False),
                                                           (False, False, True)])
def test_frozen_tail_requires_review_and_every_existing_proof(object_book, changed, proof_missing, expected):
    book = object_book
    book.settings.raw["execution"]["enabled"] = True
    book.settings.raw["strategy_four"] = {"enabled": True, "account_id": "S4"}
    app = WorkflowApplication(book.settings, ledger=book, test_mode=True)
    app.deadline = monotonic() + 120
    day, target = "2026-11-27", "2026-11-30"
    accounts = ["LLM", "S1", "S1-LT"]
    stages = []
    book.revision_state = lambda a: {"simulation_start_session": day, "settled_through": day,
                                      "valued_through": day, "restate_from": None}
    book.frozen_plan_receipt = lambda a, **kw: {"state": "UNAVAILABLE" if proof_missing and a == "S1" else "READY",
                                                "plan_id": a}
    app._refresh_inputs = lambda a, d: stages.append(("review", a)) or {"state": "ALREADY_APPLIED", "changed": changed}
    app._observe = lambda phase, fn, **kw: stages.append((phase, kw["account_id"])) or fn()
    assert app._review_frozen_tail(day, target, accounts) is expected
    assert stages[0] == ("review", "S4")
    if expected:
        assert stages == ([("review", identity) for identity in ["S4", *accounts]]
                          + [("plan", identity) for identity in [*accounts, "S4"]])
    if proof_missing:
        assert ("plan", "S4") in stages
    if changed:
        assert len(stages) == 1


@pytest.mark.parametrize('restate,protected,expected', [(None, False, []),
    ('2026-11-26', False, ['capture', 'check']), ('2026-11-26', True, ['capture', 'check', 'pin', 'work'])])
def test_frozen_restatement_uses_existing_capture_gate(object_book, monkeypatch, restate, protected, expected):
    day, target = '2026-11-27', '2026-11-30'
    book = object_book
    book.settings.raw['strategy_four'] = {'enabled': True, 'account_id': 'S4'}
    app = WorkflowApplication(book.settings, ledger=book, test_mode=True,
                              clock=lambda: datetime.fromisoformat(day + 'T20:00:00+08:00'))
    app.deadline = monotonic() + 120
    calls = []
    schedule = {'plan_allowed': True, 'completed_session': day, 'planning_target': target}
    app._schedule = lambda: schedule
    app._accounts = lambda: [{'account_id': 'S4'}]
    app._versions = lambda: [['S4', 3, 6]]
    book.frozen_plan_receipt = lambda a, **kw: {'state': 'READY', 'plan_id': 'existing-plan'}
    book.revision_state = lambda a: {'restate_from': restate, 'simulation_start_session': day}
    app._due = lambda *args: []
    book.capture_workflow_backup = lambda *args: calls.append('capture') or {'state': 'READY'}
    book.check_workflow_capture = lambda *args, **kw: calls.append('check') or protected
    app._pin_report = lambda *args: calls.append('pin')
    monkeypatch.setattr('china_stock_sim.application.workflow.optional_round',
                        lambda *args: calls.append('work') or {'state': 'FROZEN'})
    app._combined_evening(day, schedule, False)
    assert calls == expected


def test_tail_input_review_uses_only_a_current_verified_due_receipt(object_book):
    from types import SimpleNamespace
    app = WorkflowApplication(object_book.settings, ledger=object_book, test_mode=True)
    schedule = {"completed_session": "2026-11-27", "planning_target": "2026-11-30"}
    calls = []
    permitted = {"S4"}
    app.due_reuse = SimpleNamespace(
        confirmed_empty=lambda account, value: calls.append(("check", account, value)) or account in permitted,
        invalidate=lambda account: calls.append(("invalidate", account)),
    )
    app._step = lambda key, fn: fn()
    object_book.revision_state = lambda account: {"account_revision": 9}
    app.days.write = lambda name, account, body, tag: calls.append(("write", account, body["session"])) or {
        "state": "APPLIED", "changed": True}
    result = app._refresh_inputs("S4", schedule["completed_session"], reuse_schedule=schedule)
    assert result == {"state":"ALREADY_APPLIED","changed":False,"reason":"VERIFIED_NO_STATEMENT_INPUT_CHANGE"}
    assert calls == [("check","S4",schedule)]
    changed = app._refresh_inputs("LLM", schedule["completed_session"], reuse_schedule=schedule)
    assert changed["changed"] and calls[1:] == [("check","LLM",schedule),("invalidate","LLM"),
                                                 ("write","LLM",schedule["completed_session"])]


@pytest.mark.parametrize("change", ["none","changed","unknown","wrong_day","first_target"])
def test_cached_archive_tail_runs_real_account_checks(object_book, change):
    from types import SimpleNamespace
    book = object_book
    book.settings.raw["execution"]["enabled"] = True
    book.settings.raw["strategy_four"] = {"enabled": True, "account_id": "S4"}
    app = WorkflowApplication(book.settings, ledger=book, test_mode=True)
    app.deadline = monotonic() + 120
    day, target = "2026-11-27", "2026-11-30"
    accounts = ["LLM","S1","S1-LT"]
    schedule = {"completed_session": day, "planning_target": day if change == "wrong_day" else target}
    app._schedule = lambda: schedule
    app.due_reuse = SimpleNamespace()
    book.revision_state = lambda a: {"simulation_start_session": target if change == "first_target" and a == "S4" else day,
                                     "settled_through":day,"valued_through":day,"restate_from":None}
    confirmations = []
    reviews = []
    receipts = []
    def plan(a, target_session):
        receipts.append(a)
        return {"state":"ABSENT" if change=="unknown" and a=="LLM" else "READY","plan_id":a}
    book.frozen_plan_receipt=plan
    def review(a, d, *, reuse_schedule):
        assert d == day and reuse_schedule == schedule
        reviews.append(a)
        return {"state":"APPLIED","changed":change=="changed" and a=="S1"}
    app._refresh_inputs=review
    def observe(phase, fn, **kw):
        assert phase == "plan" and kw["session"] == day and kw["target_session"] == target
        result = fn()
        confirmations.append((kw["account_id"], result["state"]))
        return result
    app._observe=observe
    assert app._review_frozen_tail(day,target,accounts) is (change in {"none","first_target"})
    if change == "wrong_day":
        assert not reviews and not receipts
    elif change == "changed":
        assert reviews == ["S4","LLM","S1"] and not confirmations
    else:
        expected = [] if change == "first_target" else ["S4"]
        assert reviews == expected+accounts
        assert receipts == accounts+["S4"]
        assert confirmations == [(a, "WAITING" if change == "unknown" and a == "LLM" else "FROZEN")
                                 for a in accounts+["S4"]]
