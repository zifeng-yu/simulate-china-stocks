import hashlib
import sqlite3
from contextlib import closing

import pytest
from execution_fixtures import FIRST, PREVIOUS, execution_book
from test_ledger_queries import Ledger as StandaloneQueries
from test_llm_authorized_retry import authorize_failed, failed_target
from test_strategy_acceptance import ControlledModel, response, strategy_world

assert execution_book and strategy_world


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).digest()


def test_report_resolves_effective_policy_and_preserves_frozen_history(strategy_world):
    book, make_app, payload, revision = failed_target(strategy_world)
    ordinary = book.get_account_policy("LLM", FIRST)
    assert book.report_snapshot("LLM", FIRST)["account_policy"] == ordinary
    receipt = authorize_failed(book, payload, revision)
    assert receipt["state"] == "APPLIED"
    model = ControlledModel([response(intents=[])])
    assert make_app(client=model).recover("LLM", FIRST)["state"] == "FROZEN"
    frozen = book.get_plan("LLM", target_session=FIRST)
    database = book.root / "data/state/ledger.sqlite3"
    original = book.root / frozen["document"]["path"]
    before = file_hash(database), file_hash(original)
    attempts = book.planning_recovery("LLM", FIRST)["model_attempts"]
    policies = book.account_policies("LLM")
    standalone = StandaloneQueries(book.settings, market=book.market, test_mode=True)
    historical_report = standalone.report_snapshot("LLM", FIRST, mode="recent")
    assert historical_report["account_policy"]["policy_id"] == receipt["policy_id"]
    assert historical_report["account_policies"] == policies
    for mode in ("full", "recent"):
        for day in (PREVIOUS, FIRST, "2026-11-02"):
            report = book.report_snapshot("LLM", day, mode=mode)
            assert report["account_policy"] == book.get_account_policy("LLM", day)
            assert report["account_policies"] == policies
            if day == FIRST:
                assert report["account_policy"]["policy_id"] == receipt["policy_id"]
                plan = next(row for row in report["plans"] if row["plan_id"] == frozen["plan_id"])
                assert plan["decision_ref"]["account_policy_hash"] == report["account_policy"]["policy_hash"]
                assert len(plan["orders"]) == 0
            if day == "2026-11-02":
                assert report["account_policy"]["policy_id"] == receipt["future_policy_id"]
    assert book.planning_recovery("LLM", FIRST)["model_attempts"] == attempts
    assert len(attempts) == 3 and len(model.calls) == 1
    assert (file_hash(database), file_hash(original)) == before


def test_report_missing_grant_original_keeps_target_policy_unavailable(strategy_world):
    book, _, payload, revision = failed_target(strategy_world)
    assert authorize_failed(book, payload, revision)["state"] == "APPLIED"
    grant = book.planning_recovery("LLM", FIRST)["retry_authorization"]
    original = book.root / grant["authorization_document"]["path"]
    original.write_text("{}", encoding="utf-8")
    report = book.report_snapshot("LLM", FIRST, mode="recent")
    assert report["account_policy"]["state"] == "AUDIT_UNAVAILABLE"
    assert report["account_policy"] in report["account_policies"]
    standalone = StandaloneQueries(book.settings, market=book.market, test_mode=True)
    assert standalone.report_snapshot("LLM", FIRST)["account_policy"]["state"] == "AUDIT_UNAVAILABLE"
    future = book.report_snapshot("LLM", "2026-11-02", mode="recent")
    assert future["account_policy"]["policy_id"] == grant["future_policy_id"]


@pytest.mark.parametrize("with_grant", [False, True])
def test_standalone_history_with_missing_policy_rows_stays_unavailable(strategy_world, with_grant):
    book, _, payload, revision = failed_target(strategy_world)
    if with_grant:
        assert authorize_failed(book, payload, revision)["state"] == "APPLIED"
    with closing(sqlite3.connect(book.settings.database)) as db:
        db.execute("DELETE FROM account_policies WHERE account_id='LLM'")
        db.commit()
    before = file_hash(book.settings.database)
    standalone = StandaloneQueries(book.settings, market=book.market, test_mode=True)
    report = standalone.report_snapshot("LLM", FIRST, mode="recent")
    assert report["account_policy"]["state"] == "AUDIT_UNAVAILABLE"
    assert report["account_policies"] == ([report["account_policy"]] if with_grant else [])
    assert file_hash(book.settings.database) == before
