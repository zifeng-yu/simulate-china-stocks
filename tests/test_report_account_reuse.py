"""Public-entry tests for account checkpoints and the stable publication switch."""

import json
import os
import sqlite3
from dataclasses import replace
from datetime import date, timedelta
from time import monotonic

import pytest
from execution_fixtures import CODES, FIRST, advance, execution_book, set_quote
from test_execution_integration import settle
from test_interface_reporting import Page, fixture_strategy
from test_ledger_cross_layer import close
from test_ledger_trading import call

from china_stock_sim.ledger.report_inputs import ReportDeferred
from china_stock_sim.ledger.store import read_snapshot
from china_stock_sim.reporting import account_cache as cache
from china_stock_sim.reporting import ledger as reporting

assert execution_book
ACCOUNTS = ["LLM", "S1", "S1-LT", "S4"]


@pytest.fixture
def four_accounts(execution_book):
    book = execution_book
    plan, _, request = fixture_strategy(book, nested=True)
    assert (
        book.create_account(
            {"account_id": "S4", "strategy_id": "S4", "initial_cash_fen": 5000000},
            operation_id="add-s4",
        )["state"]
        == "APPLIED"
    )
    advance(book, FIRST)
    assert settle(book, plan)["completion_status"] == "COMPLETE"
    close(book, FIRST)
    return book, request


def change(book, account, step, **fields):
    assert (
        call(
            book,
            "record_step_result",
            {"step": step, "status": "SUCCEEDED", "effective_date": FIRST, **fields},
            account=account,
        )["state"]
        == "APPLIED"
    )


def publish(book, settings=None, **kwargs):
    return reporting.write_ledger_report(
        settings or book.settings, read_snapshot(book.settings), ledger=book, **kwargs
    )


def manifest(book):
    return (book.settings.report.parent / ".publication.json").read_bytes()


def assert_work(result, expected):
    for account, row in result["account_metrics"].items():
        assert row["full_snapshots"] == row["full_audits"] == int(account in expected)
        assert row["cache_hits"] == int(account not in expected)


def test_account_work_and_full_generation_equivalence(four_accounts, monkeypatch):
    book, request = four_accounts
    snapshots, audits = [], []
    full, audit = book.report_snapshot, reporting.audit_account

    def snapshot(account, **kwargs):
        snapshots.append(account)
        return full(account, **kwargs)

    def audited(root, report, **kwargs):
        audits.append(report["account"]["account_id"])
        return audit(root, report, **kwargs)

    monkeypatch.setattr(book, "report_snapshot", snapshot)
    monkeypatch.setattr(reporting, "audit_account", audited)

    def compare(expected, settings=None):
        snapshots.clear()
        audits.clear()
        result = publish(book, settings)
        assert_work(result, expected)
        assert snapshots == audits == expected
        incremental = manifest(book)
        with monkeypatch.context() as scoped:
            scoped.setattr(cache, "lookup", lambda *args, **kwargs: (None, "TEST_FULL"))
            assert_work(publish(book, settings), ACCOUNTS)
        assert manifest(book) == incremental
        return result

    compare(ACCOUNTS)
    compare([])
    assert reporting.recover_ledger_report(book.settings, book)
    change(book, "S4", "progress")
    compare(["S4"])
    change(book, "S1", "progress")
    change(book, "S4", "more-progress")
    compare(["S1", "S4"])
    revision = book.revision_state("S4")
    change(book, "S4", "report", rendered_revision=revision["report_revision"])
    assert reporting.recover_ledger_report(book.settings, book) is None
    compare([])
    settings = replace(book.settings, default_account="S4")
    assert reporting.recover_ledger_report(settings, book) is None
    compare([], settings)
    assert Page(settings.report.read_text()).selected == ["S4"]
    compare([])
    book.test_now[0] += timedelta(minutes=2)
    set_quote(book, CODES[0], FIRST, "15", fetched=book._now().isoformat())
    assert reporting.recover_ledger_report(book.settings, book) is None
    compare([])
    rows = json.loads(Page(book.settings.report.read_text()).scripts["report-data"])
    holding = next(r for r in rows if r["account"]["account_id"] == "LLM")["trading"]["holdings"][0]
    assert holding["quote"]["close"] == "15" and holding["price"] == "10.00"
    original = book.root / request["decision_ref"]["decision_core"]["path"]
    original.unlink()
    assert reporting.recover_ledger_report(book.settings, book) is None
    compare(["LLM"])
    assert "AUDIT_UNAVAILABLE" in book.settings.report.read_text()
    # The partial publication must never become a successful recovery.
    assert reporting.recover_ledger_report(book.settings, book) is None
    assert_work(publish(book), ["LLM"])


def test_deadline_resume_and_pre_switch_races(four_accounts, monkeypatch):
    book, _ = four_accounts
    assert_work(publish(book), ACCOUNTS)
    old_page = book.settings.report.read_bytes()
    for account in ACCOUNTS:
        change(book, account, "force")
    now = monotonic()
    clock = [now]
    original = cache.checkpoint

    def save(*args):
        result = original(*args)
        if args[1] == "S1":
            clock[0] = now + 3
        return result

    with monkeypatch.context() as scoped:
        scoped.setattr(cache, "checkpoint", save)
        scoped.setattr(cache, "monotonic", lambda: clock[0])
        with pytest.raises(ReportDeferred, match="BUDGET"):
            publish(book, deadline=now + 2)
    assert old_page == book.settings.report.read_bytes()
    assert reporting.recover_ledger_report(book.settings, book) is None
    assert_work(publish(book), ACCOUNTS[2:])
    assert all(book.revision_state(a)["report_pending"] for a in ACCOUNTS)
    stage = reporting.stage
    for action, expected in [("revision", ["S4"]), ("ack", []), ("market", [])]:

        def race(name, callback, **kwargs):
            if name == "report.switch":
                if action == "market":
                    set_quote(book, CODES[0], FIRST, "16", fetched=book._now().isoformat())
                elif action == "ack":
                    change(
                        book,
                        "S4",
                        "report",
                        rendered_revision=book.revision_state("S4")["report_revision"],
                    )
                else:
                    change(book, "S4", "before-switch")
            return stage(name, callback, **kwargs)

        page = book.settings.report.read_bytes()
        with monkeypatch.context() as scoped:
            scoped.setattr(reporting, "stage", race)
            with pytest.raises(ReportDeferred, match="INPUT_CHANGED"):
                publish(book)
        assert book.settings.report.read_bytes() == page
        assert_work(publish(book), expected)

    old_manifest = manifest(book)
    change(book, "S4", "before-manifest")
    write = reporting.atomic_text

    def crash(path, body):
        if path.name == ".publication.json":
            raise OSError("interrupted after switch")
        write(path, body)

    with monkeypatch.context() as scoped:
        scoped.setattr(reporting, "atomic_text", crash)
        with pytest.raises(OSError, match="after switch"):
            publish(book)
    assert old_manifest == manifest(book)
    assert reporting.recover_ledger_report(book.settings, book) is None
    page = Page(book.settings.report.read_text())
    assert all(
        (book.settings.report.parent / link).is_file()
        for link in page.links
        if link != "../index.html" and not link.startswith(("#", "/", "http"))
    )
    assert_work(publish(book), [])
    assert reporting.recover_ledger_report(book.settings, book)


def test_time_scope_validator_and_restored_database(four_accounts, monkeypatch):
    book, _ = four_accounts
    assert_work(publish(book), ACCOUNTS)
    version = cache.code_identity()
    with monkeypatch.context() as scoped:
        scoped.setattr(cache, "code_identity", lambda: ("changed", version[1]))
        assert reporting.recover_ledger_report(book.settings, book) is None
        assert_work(publish(book), ACCOUNTS)
    assert_work(publish(book), ACCOUNTS)
    db = book.settings.database
    replacement = db.with_suffix(".replacement")
    with sqlite3.connect(db) as src, sqlite3.connect(replacement) as dest:
        src.backup(dest)
    os.replace(replacement, db)
    assert_work(publish(book), ACCOUNTS)
    advance(book, "2026-11-02", "08:58:00")
    assert (
        call(
            book,
            "save_rebalance_task",
            {
                "task_id": "rb",
                "start_session": "2026-11-02",
                "end_session": "2026-11-02",
                "targets": [{"code": CODES[0], "side": "BUY", "quantity": 100}],
            },
            account="S1",
        )["state"]
        == "APPLIED"
    )
    assert_work(publish(book), ACCOUNTS)
    advance(book, "2026-11-02", "09:00:01")
    assert_work(publish(book), ACCOUNTS)
    advance(book, "2026-11-02", "18:09:59")
    assert_work(publish(book), [])
    advance(book, "2026-11-02", "18:10:00")
    assert_work(publish(book), ["S1"])
    advance(book, "2026-11-03", "00:01:00")
    assert_work(publish(book), ACCOUNTS)
    # Legacy scope change with unchanged revision numbers. Keep the old open order
    # visible until the obligation is resolved, even after it leaves recent60.
    with sqlite3.connect(db) as conn:
        (raw,) = conn.execute(
            "SELECT data FROM daily_nav WHERE account_id='LLM' LIMIT 1"
        ).fetchone()
        for i in range(1, 65):
            day = (date.fromisoformat(FIRST) + timedelta(days=i)).isoformat()
            row = {**json.loads(raw), "session": day, "id": "scope-" + day}
            conn.execute(
                "INSERT INTO daily_nav(id,account_id,data) VALUES(?,'LLM',?)",
                (row["id"], json.dumps(row)),
            )
        conn.execute(
            "UPDATE orders SET data=json_set(data,'$.status','PENDING') WHERE account_id='LLM'"
        )
    advance(book, "2027-01-05", "18:11:00")
    assert_work(publish(book), ACCOUNTS)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE orders SET data=json_set(data,'$.status','FILLED') WHERE account_id='LLM'"
        )
    assert_work(publish(book), ["LLM"])
    assert not json.loads(Page(book.settings.report.read_text()).scripts["report-data"])[0][
        "audit"
    ]["plans"]


def test_restart_asset_and_confirmation_guards(four_accounts, monkeypatch):
    import subprocess
    import sys

    book, _ = four_accounts
    publish(book)
    # A new interpreter cannot reuse in-memory originals or verification objects.
    code = """
import json, sys
from datetime import datetime
from pathlib import Path
from china_stock_sim.config import load_settings
from china_stock_sim.ledger import LedgerService
from china_stock_sim.ledger.store import read_snapshot
from china_stock_sim.reporting.ledger import write_ledger_report
s = load_settings(Path(sys.argv[1]))
b = LedgerService(s, test_mode=True, clock=lambda: datetime.fromisoformat(sys.argv[2]))
print(json.dumps(write_ledger_report(s, read_snapshot(s), ledger=b)))
"""

    def fresh():
        return json.loads(
            subprocess.check_output(
                [sys.executable, "-B", "-c", code, str(book.root), book._now().isoformat()],
                text=True,
            )
        )

    assert_work(fresh(), [])
    header = cache.header_name("S4")
    payload = cache.on_disk(book.root, header + ".payload")
    payload.write_bytes(b"{}")
    assert_work(fresh(), ["S4"])
    item = next(
        p
        for p in json.loads(manifest(book))["files"]
        if "/strategies/" in p and p.endswith("LLM-audit.json") and p.count("/") == 3
    )
    (book.root / item).write_bytes(b"damaged export")
    assert reporting.recover_ledger_report(book.settings, book) is None
    assert_work(fresh(), ["LLM"])
    assert reporting.recover_ledger_report(book.settings, book)
    # A report-only mutation may leave the financial revision untouched between
    # switch and ACK. Confirm the delivered generation and leave newer work pending.
    revision = book.revision_state("S4")
    change(book, "S4", "changed-before-ack")
    seen = revision["report_revision"]
    result = call(
        book,
        "record_step_result",
        {
            "step": "report",
            "status": "SUCCEEDED",
            "rendered_revision": seen,
            "effective_date": FIRST,
        },
        account="S4",
        op=f"published:{seen}",
        expected=revision["account_revision"],
    )
    assert result["state"] == "APPLIED"
    current = book.revision_state("S4")
    assert current["last_rendered_revision"] == seen < current["report_revision"]
    assert current["report_pending"]


def test_stale_header_precedes_large_payload(four_accounts, monkeypatch):
    book, _ = four_accounts
    publish(book)
    change(book, "S4", "new-revision")
    payload = cache.on_disk(book.root, cache.header_name("S4") + ".payload")
    read = cache.bounded

    def checked(path, limit):
        assert path != payload, "an invalidated account must not read the old display payload"
        return read(path, limit)

    monkeypatch.setattr(cache, "bounded", checked)
    assert_work(publish(book), ["S4"])


def test_unit_budget_and_market_original_race(four_accounts, monkeypatch):
    book, _ = four_accounts
    start = monotonic()
    clock = [start]
    stage = cache.stage
    completed = []

    def interrupt(name, callback, **kwargs):
        result = stage(name, callback, **kwargs)
        if name.startswith("report.verify_"):
            completed.append(name)
            clock[0] = start + 3
        return result

    with monkeypatch.context() as scoped:
        scoped.setattr(cache, "stage", interrupt)
        scoped.setattr(cache, "monotonic", lambda: clock[0])
        with pytest.raises(ReportDeferred, match="BUDGET"):
            publish(book, deadline=start + 2)
    assert completed == ["report.verify_decision"]
    assert not book.settings.report.exists()

    # Enforce the single-decision boundary: the next pass may inspect the
    # durable proof, but it must not reopen a completed cold validation unit.
    def repeated(*args, **kwargs):
        pytest.fail("completed decision failed to resume from its verified receipt")

    with monkeypatch.context() as scoped:
        scoped.setattr(cache, "verify_decision_record", repeated)
        assert_work(publish(book, deadline=monotonic() + 30), ACCOUNTS)
    prior = book.settings.report.read_bytes()
    quote = book.market.prices(CODES[0], FIRST, FIRST, knowledge_cutoff=book._now().isoformat())
    original = book.root / quote.data[0]["_provenance"]["raw_ref"]
    switch = reporting.stage

    def damage(name, callback, **kwargs):
        if name == "report.switch":
            original.write_bytes(b"{}")
        return switch(name, callback, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(reporting, "stage", damage)
        with pytest.raises(ReportDeferred, match="INPUT_CHANGED"):
            publish(book)
    assert book.settings.report.read_bytes() == prior
    assert reporting.recover_ledger_report(book.settings, book) is None


def test_future_policy_and_compressed_original_invalidation(four_accounts):
    from china_stock_sim.ledger.document_objects import archive_document

    book, request = four_accounts
    ref = request["decision_ref"]["decision_core"]
    archived = archive_document(book.root, ref)
    assert_work(publish(book), ACCOUNTS)
    assert_work(publish(book), [])
    old = book.revision_state("S4")
    updated = book.schedule_account_policy(
        "S4",
        {"effective_session": "2026-11-02", "reason": "isolated policy projection"},
        operation_id="future-policy",
        expected_revision=old["account_revision"],
    )
    assert updated["state"] == "APPLIED"
    assert_work(publish(book), ["S4"])
    path = book.root / archived["object_ref"]["_evidence_ref"]["path"]
    path.chmod(0o600)
    value = bytearray(path.read_bytes())
    value[len(value) // 2] ^= 1
    path.write_bytes(value)
    assert reporting.recover_ledger_report(book.settings, book) is None
    assert_work(publish(book), ["LLM"])
    assert "AUDIT_UNAVAILABLE" in book.settings.report.read_text()
    assert reporting.recover_ledger_report(book.settings, book) is None


@pytest.mark.parametrize("change", ["hardlink", "tampered", "replaced", "expired", "read_only", "race"])
def test_report_recovers_only_authenticated_metadata_changes(tmp_path, monkeypatch, change):
    import hashlib

    from china_stock_sim.ledger import decision_evidence as evidence
    from china_stock_sim.ledger.document_objects import file_identity
    from china_stock_sim.ledger.kernel import EvidenceChanged, digest
    from china_stock_sim.ledger.report_inputs import ReportDeferred
    from china_stock_sim.reporting.proof_reuse import ReportProofReuse

    rel = "data/plans/test.json"
    path = tmp_path / rel
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"version":1}')
    original = path.read_bytes()
    stamp = file_identity(path)
    key = digest(["account", "decision"])
    item = {"path": rel, "sha256": hashlib.sha256(original).hexdigest(),
            "file_identity": stamp, "content_hash": digest({"version": 1})}
    doc = digest([rel, item["content_hash"], False])
    with evidence.verification_scope(tmp_path, persist=True):
        evidence.remember_validation(tmp_path, "strategy_decision", key, [item])
        evidence.remember_validation(tmp_path, "backup_document_references", doc, [item],
                                     details={"info": item, "projection": [[], [], [], {}, {}, {}]})
    if change == "replaced":
        replacement = path.with_suffix(".new")
        replacement.write_bytes(original)
        replacement.replace(path)
    elif change == "tampered":
        path.write_bytes(b'{"version":2}')
    os.link(path, path.with_suffix(".alias"))
    os.utime(path, ns=(path.stat().st_atime_ns, stamp[3]))
    assert not evidence.cached_validation(tmp_path, "strategy_decision", key, persistent_only=True)
    with evidence.verification_scope(tmp_path, persist=change != "read_only"):
        reuse = ReportProofReuse()
        if change == "race":
            def moved(*args):
                raise EvidenceChanged(rel)
            monkeypatch.setattr("china_stock_sim.reporting.proof_reuse._verified_backup_file", moved)
            with pytest.raises(ReportDeferred, match="REPORT_INPUT_CHANGED"):
                reuse.recover(tmp_path, "strategy_decision", key, None)
        elif change == "expired":
            with pytest.raises(ReportDeferred, match="REPORT_BUDGET_EXHAUSTED"):
                reuse.recover(tmp_path, "strategy_decision", key, monotonic() - 1)
        else:
            assert reuse.recover(tmp_path, "strategy_decision", key, None) == (change == "hardlink")
    assert evidence.cached_validation(tmp_path, "strategy_decision", key, persistent_only=True) == (change == "hardlink")
    projected = evidence.validation_details(tmp_path, "backup_document_references", doc)
    if change == "hardlink":
        assert projected["info"]["file_identity"] == file_identity(path)
    else:
        assert projected is None


def test_public_target_without_s4_status_is_selectable_per_eligible_account(four_accounts):
    book, _ = four_accounts
    target = '2026-11-03'
    result = publish(book, planning={'target': target})
    assert result['state'] == 'LEDGER_REPORT'
    page = book.settings.report.read_text()
    assert '当前目标 '+target in page and f'<option value="{target}" selected' in page


def test_display_only_immutable_proofs_never_authorize_other_verifiers(four_accounts, monkeypatch):
    from china_stock_sim.ledger import decision_evidence as evidence
    from china_stock_sim.reporting import account_cache
    book, _ = four_accounts
    publish(book)
    head = account_cache.receipt(book.root, account_cache.header_name('LLM'))
    kinds = [('public_plan_summary', head['plans'][0]), ('strategy_decision', head['decisions'][0])]
    with evidence.report_document_scope():
        for kind, key in kinds:
            assert evidence.cached_validation(book.root, kind, key, persistent_only=True)
    # A new broad verifier always owes its own proof. An unchanged display
    # verifier can read only its physically-bound immutable report certificates.
    rule = evidence._report_document_rule(evidence.verification_identity())
    monkeypatch.setattr(evidence, 'verification_identity', lambda: 'a' * 64)
    monkeypatch.setattr(evidence, '_report_document_rule', lambda _: rule)
    for kind, key in kinds:
        assert not evidence.cached_validation(book.root, kind, key, persistent_only=True)
    with evidence.report_document_scope():
        for kind, key in kinds:
            assert evidence.cached_validation(book.root, kind, key, persistent_only=True)
        proof = evidence._receipt(book.root, evidence._validation_key(book.root, *kinds[0]))
        path = book.root / proof['dependencies'][0]['path']
        path.write_bytes(b'changed original')
        assert not evidence.cached_validation(book.root, *kinds[0], persistent_only=True)
    monkeypatch.setattr(evidence, '_report_document_rule', lambda _: 'b' * 64)
    with evidence.report_document_scope():
        assert not evidence.cached_validation(book.root, *kinds[1], persistent_only=True)


@pytest.mark.parametrize(('input_changed', 'rule_changed', 'reason'), [
    (True, False, 'INPUT_CHANGED'), (False, True, 'VALIDATOR_CHANGED'),
    (True, True, 'INPUT_AND_VALIDATOR_CHANGED'),
])
def test_report_distinguishes_inputs_and_validator(four_accounts, input_changed, rule_changed, reason):
    from china_stock_sim.ledger.report_inputs import report_inputs
    from china_stock_sim.reporting import account_cache
    book, _ = four_accounts
    publish(book)
    version = account_cache.code_identity()[0]
    with report_inputs(book) as inputs:
        scope = inputs.accounts['LLM']
        if input_changed:
            scope = replace(scope, key='x')
        assert account_cache.lookup(book.root, 'LLM', scope, 'changed' if rule_changed else version) == (None, reason)


def test_report_document_rule_isolates_export_but_keeps_document_reader(monkeypatch):
    from china_stock_sim.ledger import decision_evidence as evidence

    identity = evidence.verification_identity()
    hashes = dict(evidence._RULE_CACHE[0])
    rule = evidence._report_document_rule(identity)
    try:
        for name, expected in [('market/evidence.py', True), ('ledger/document_objects.py', False)]:
            updated = {**hashes, name: '7' * 64}
            monkeypatch.setattr(evidence, '_RULE_CACHE', (tuple(updated.items()), identity))
            evidence._report_document_rule.cache_clear()
            assert (evidence._report_document_rule(identity) == rule) is expected
    finally:
        evidence._report_document_rule.cache_clear()
