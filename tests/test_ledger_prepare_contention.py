"""Normal authorized prepare under real SQLite rollback-journal reader contention."""

import sqlite3
from contextlib import closing
from time import monotonic

import pytest
from execution_fixtures import FIRST, advance, execution_book
from test_llm_authorized_retry import authorize_failed, failed_target
from test_strategy_acceptance import ControlledModel, response, strategy_world

from china_stock_sim.ledger import strategy_decisions
from china_stock_sim.ledger.kernel import ledger_write_budget

assert execution_book and strategy_world


@pytest.mark.parametrize("outcome", ["released", "persistent", "cutoff"])
def test_public_authorized_prepare_commit_contention(strategy_world, monkeypatch, outcome):
    book, make_app, payload, revision = failed_target(strategy_world)
    previous = book.planning_recovery("LLM", FIRST)["model_attempts"]
    assert authorize_failed(book, payload, revision)["state"] == "APPLIED"
    model = ControlledModel([response(intents=[])])
    app = make_app(client=model)
    receipts = []
    phases = []
    method = book.prepare_strategy_decision
    with closing(sqlite3.connect(book.settings.database, timeout=0)) as reader:
        assert reader.execute("PRAGMA journal_mode").fetchone()[0] == "delete"

        def prepare(*args, **kwargs):
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM account_state").fetchone()
            with ledger_write_budget(monotonic() + 1):
                receipt = method(*args, **kwargs)
            receipts.append(receipt)
            return receipt

        def event(kind, **fields):
            if kind != "ledger.prepare_commit":
                return
            phases.append((fields["state"], fields["reason"], fields["attempt_number"]))
            if fields["state"] == "WAITING":
                if outcome == "released":
                    reader.rollback()
                if outcome == "cutoff":
                    advance(book, FIRST, "09:00:00")

        monkeypatch.setattr(book, "prepare_strategy_decision", prepare)
        monkeypatch.setattr("china_stock_sim.runtime.recording.emit_event", event)
        result = app.prepare("LLM", FIRST)
        assert phases[0] == ("WAITING", "SQLITE_BUSY_AT_PREPARE_COMMIT", 1)
        assert len(receipts) == 1 and not model.calls
        assert book.planning_recovery("LLM", FIRST)["model_attempts"] == previous
    if outcome == "released":
        assert result["state"] == "PREPARED" and phases[-1][0:2] == (
            "APPLIED",
            "PREPARE_COMMIT_RESUMED",
        )
        assert phases[-1][2] > 1 and receipts[0]["state"] == "APPLIED"
        assert app.recover("LLM", FIRST)["state"] == "FROZEN" and len(model.calls) == 1
        assert len(book.planning_recovery("LLM", FIRST)["model_attempts"]) == 3
    else:
        assert (
            book.get_strategy_decision("LLM", target_session=FIRST)["document"]
            == payload["prior_decision_ref"]
        )
        assert not book.get_plan_header("LLM", target_session=FIRST)
        if outcome == "persistent":
            assert result["state"] == "BUSY" and receipts[0] == {
                "state": "BUSY",
                "reason": "LEDGER_DATABASE_BUSY",
                "transaction_phase": "COMMIT",
            }
            assert phases[-1][:2] == ("BUSY", "SQLITE_BUSY_AT_PREPARE_COMMIT")
        else:
            assert receipts[0]["state"] == "INVALID_INPUT" and phases[-1][:2] == (
                "MISSED_CUTOFF",
                "PREPARE_COMMIT_CUTOFF",
            )


def test_immutable_eligibility_history_is_verified_after_releasing_sqlite_snapshot(
    strategy_world, monkeypatch
):
    book, make_app, _ = strategy_world
    assert make_app().publish("LLM", FIRST)["state"] == "FROZEN"
    real = strategy_decisions.verify_decision_record
    examined = []

    def verify(*a, **kw):
        with closing(sqlite3.connect(book.settings.database, timeout=0)) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            writer.rollback()
        examined.append(True)
        return real(*a, **kw)

    monkeypatch.setattr(strategy_decisions, "verify_decision_record", verify)
    assert not book.initial_strategy_evaluated("LLM", "2026-11-02") and examined
