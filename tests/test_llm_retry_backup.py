"""Restoration must authenticate both sides of an explicitly reopened model target."""
import json
import sqlite3
from contextlib import closing

import pytest
from execution_fixtures import FIRST, execution_book
from test_llm_authorized_retry import authorize_failed, failed_target
from test_strategy_acceptance import ControlledModel, response, strategy_world

from china_stock_sim.config import load_settings
from china_stock_sim.ledger import LedgerService
from china_stock_sim.ledger.backup_verification import strategy_integrity

__all__ = ["execution_book", "strategy_world"]


def check(book):
    with closing(sqlite3.connect(book.settings.database.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return strategy_integrity(book.root, db)


def test_archive_accepts_failed_target_authorized_transition_and_success(strategy_world, tmp_path):
    book, make_app, payload, revision = failed_target(strategy_world)
    assert check(book) == []
    receipt = authorize_failed(book, payload, revision)
    assert receipt["state"] == "APPLIED"
    assert check(book) == []
    client = ControlledModel([response(intents=[])])
    assert make_app(client=client).recover("LLM", FIRST)["state"] == "FROZEN"
    assert check(book) == []
    captured = book.backup(label="manual")
    assert captured["state"] == "COMPLETE", captured.get("evidence")
    root = tmp_path / "restored-model-retry"
    restored = book.restore_backup(captured["backup_id"], root)
    assert restored["state"] == "RESTORED_AUDIT_PARTIAL" and restored["market_archive_required"]
    reopened = LedgerService(load_settings(root))
    assert check(reopened) == []
    assert reopened.get_account_policy("LLM", FIRST) == book.get_account_policy("LLM", FIRST)
    assert reopened.get_strategy_decision("LLM", target_session=FIRST) == book.get_strategy_decision("LLM", target_session=FIRST)
    assert reopened.planning_recovery("LLM", FIRST)["model_attempts"] == book.planning_recovery("LLM", FIRST)["model_attempts"]


@pytest.mark.parametrize("damage", ["first_attempt", "third_authority", "skipped_sequence", "missing_grant"])
def test_invalid_or_unbound_retried_claim_rejects_archive(strategy_world, damage):
    book, make_app, payload, revision = failed_target(strategy_world)
    assert authorize_failed(book, payload, revision)["state"] == "APPLIED"
    assert make_app(client=ControlledModel([response(intents=[])])).recover("LLM", FIRST)["state"] == "FROZEN"
    assert not check(book)
    with sqlite3.connect(book.settings.database) as db:
        if damage == "missing_grant":
            db.execute("delete from job_runs where account_id=? and id=?", ("LLM", "llm-retry:" + FIRST))
        else:
            number = 1 if damage == "first_attempt" else 3
            row = db.execute("select id,data from model_attempts where account_id=? and "
                             "json_extract(data,'$.target_session')=? and json_extract(data,'$.attempt_number')=?",
                             ("LLM", FIRST, number)).fetchone()
            item = json.loads(row[1])
            if damage == "first_attempt":
                item["reason"] = "ALTERED_AFTER_APPLICATION"
            elif damage == "third_authority":
                item.pop("retry_authorization_document")
            else:
                item["attempt_number"] = 4
            db.execute("update model_attempts set data=? where account_id=? and id=?",
                       (json.dumps(item), "LLM", row[0]))
    assert check(book)
