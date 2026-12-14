"""Financial cutoff proofs, including a crash between durable COMMIT and its independent witness."""

import json
import sqlite3
from datetime import datetime

import pytest
from test_ledger_trading import DAY, book, call, plan_payload

from china_stock_sim.ledger import freeze_witness
from china_stock_sim.ledger.kernel import LedgerError
from china_stock_sim.ledger.monitoring import read_runtime_facts

assert book


def records(book, table):
    with sqlite3.connect(book.settings.database) as db:
        return db.execute(f"SELECT count(*) FROM {table} WHERE account_id=?", ("LLM",)).fetchone()[
            0
        ]


def test_missing_cutoff_keeps_prior_reason_and_never_reverses(book):
    payload = plan_payload(book)
    cause = {"target_session": DAY, "reason": "MODEL_FAILED"}
    missed = {"target_session": DAY, "reason": "MISSED_CUTOFF"}
    assert call(book, "record_no_plan", cause)["state"] == "APPLIED"
    assert call(book, "record_no_plan", missed)["state"] == "INVALID_INPUT"
    book.test_now[0] = datetime.fromisoformat(DAY + "T09:00:00+08:00")
    assert call(book, "record_no_plan", missed)["state"] == "APPLIED"
    assert call(book, "record_no_plan", cause)["state"] == "CONFLICT"
    assert call(book, "record_no_plan", missed)["state"] == "ALREADY_APPLIED"
    receipt = book.no_plan_status("LLM", DAY)
    assert (
        receipt["status"] == "MISSED_CUTOFF"
        and receipt["prior_no_plan"]["status"] == "MODEL_FAILED"
    )
    assert call(book, "freeze_plan", payload)["state"] == "CONFLICT"
    assert records(book, "orders") == records(book, "reservations") == 0


@pytest.mark.parametrize("orders", [None, []], ids=["order", "legal-empty"])
def test_durable_witness_and_idempotency_after_cutoff(book, orders):
    payload = plan_payload(book, orders=orders)
    written = call(book, "freeze_plan", payload, op="same-op")
    assert written["state"] == "APPLIED"
    with sqlite3.connect(book.settings.database) as db:
        proof = json.loads(
            db.execute(
                "SELECT data FROM job_runs WHERE account_id='LLM' AND id=?",
                ("freeze-witness:" + payload["plan_id"],),
            ).fetchone()[0]
        )["binding"]
    assert (
        proof["commit_id"] == written["commit_id"]
        and proof["observed_at"] == written["confirmed_at"]
    )
    book.test_now[0] = datetime.fromisoformat(DAY + "T09:00:01+08:00")
    replay = call(book, "freeze_plan", payload, op="same-op")
    assert replay["state"] == "ALREADY_APPLIED" and replay["commit_id"] == written["commit_id"]
    assert (
        call(book, "record_no_plan", {"target_session": DAY, "reason": "MISSED_CUTOFF"})["state"]
        == "CONFLICT"
    )
    assert records(book, "orders") == records(book, "reservations") == (0 if orders == [] else 1)


def test_committed_after_cutoff_is_quarantined_from_readers_and_competitors(book, monkeypatch):
    clock = book.test_now
    original = freeze_witness.observe_commit

    def late(settings, pending, now):
        clock[0] = datetime.fromisoformat(DAY + "T09:00:00+08:00")
        return original(settings, pending, now)

    monkeypatch.setattr(freeze_witness, "observe_commit", late)
    payload = plan_payload(book)
    response = call(book, "freeze_plan", payload, op="late")
    assert response["state"] == "WAITING_FREEZE_CONFIRMATION"
    assert records(book, "plans") == records(book, "orders") == records(book, "reservations") == 1
    with pytest.raises(LedgerError, match="待权威核对"):
        book.execution_view("LLM", payload["plan_id"])
    assert book.revision_state("LLM")["pending_freeze"]["plan_id"] == payload["plan_id"]
    assert book.revision_state("S1").get("pending_freeze") is None
    facts = read_runtime_facts(book.settings, [DAY])
    states = {r["account_id"]: r["state"] for r in facts["accounts"]}
    assert states["LLM"] == "UNKNOWN" and states["S1"] == "READY"
    assert book.recover_freeze_confirmation("LLM", DAY)["state"] == "WAITING_FREEZE_CONFIRMATION"
    retry = book.freeze_plan("LLM", payload, operation_id="late", expected_revision=0)
    assert retry["state"] == "WAITING_FREEZE_CONFIRMATION"
    conflict = book.record_no_plan(
        "LLM",
        {"target_session": DAY, "reason": "MISSED_CUTOFF"},
        operation_id="competitor",
        expected_revision=0,
    )
    assert conflict["state"] == "WAITING_FREEZE_CONFIRMATION" and records(book, "reservations") == 1


def test_restart_while_open_can_witness_original_transaction_without_resubmitting(
    book, monkeypatch
):
    original = freeze_witness.observe_commit

    def lost(settings, pending, now):
        raise OSError("test: failure after SQLite COMMIT")

    monkeypatch.setattr(freeze_witness, "observe_commit", lost)
    payload = plan_payload(book)
    assert call(book, "freeze_plan", payload, op="original")["state"] != "APPLIED"
    assert book.revision_state("LLM")["pending_freeze"]
    monkeypatch.setattr(freeze_witness, "observe_commit", original)
    assert book.recover_freeze_confirmation("LLM", DAY)["state"] == "APPLIED"
    assert book.revision_state("LLM").get("pending_freeze") is None
    assert records(book, "orders") == records(book, "reservations") == 1
    assert call(book, "freeze_plan", payload, op="original")["state"] == "ALREADY_APPLIED"


def test_missing_new_witness_cannot_reenable_execution(book):
    payload = plan_payload(book)
    assert call(book, "freeze_plan", payload)["state"] == "APPLIED"
    with sqlite3.connect(book.settings.database) as db:
        db.execute(
            "DELETE FROM job_runs WHERE id=? AND account_id='LLM'",
            ("freeze-witness:" + payload["plan_id"],),
        )
    with pytest.raises(LedgerError):
        book.execution_view("LLM", payload["plan_id"])
    with pytest.raises(LedgerError):
        book.get_plan_header("LLM", target_session=DAY)


def test_competing_missing_record_cannot_interleave_after_financial_commit(book, monkeypatch):
    original = freeze_witness.observe_commit
    attempts = []

    def independent_check(settings, pending, now):
        competing = book.record_no_plan(
            "LLM",
            {"target_session": DAY, "reason": "MODEL_FAILED"},
            operation_id="competing-job",
            expected_revision=0,
        )
        attempts.append(competing["state"])
        return original(settings, pending, now)

    monkeypatch.setattr(freeze_witness, "observe_commit", independent_check)
    assert call(book, "freeze_plan", plan_payload(book))["state"] == "APPLIED"
    assert attempts == ["CONFLICT"]
    assert book.no_plan_status("LLM", DAY) is None
    assert records(book, "reservations") == 1


def test_new_freeze_cannot_be_read_as_legacy_by_dropping_header_markers(book):
    payload = plan_payload(book)
    assert call(book, "freeze_plan", payload)["state"] == "APPLIED"
    with sqlite3.connect(book.settings.database) as db:
        db.execute(
            "UPDATE plans SET data=json_remove(data,'$.freeze_operation_id','$.freeze_protocol') WHERE id=?",
            (payload["plan_id"],),
        )
    with pytest.raises(LedgerError) as error:
        book.get_plan_header("LLM", target_session=DAY)
    assert error.value.state == "INTEGRITY_ERROR"
