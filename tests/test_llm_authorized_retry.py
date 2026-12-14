"""Public ledger and strategy entry coverage for one explicitly authorized exhausted target."""

from copy import deepcopy

import pytest
from execution_fixtures import FIRST, advance, execution_book
from test_strategy_acceptance import (
    ControlledModel,
    response,
    strategy_world,
    use_legacy_two_attempt_policy,
)

from china_stock_sim.ledger.account_policies import current_definition
from china_stock_sim.ledger.kernel import digest
from china_stock_sim.models.base import ModelResult

assert execution_book and strategy_world


def failed_target(strategy_world):
    book, make_app, _ = strategy_world
    use_legacy_two_attempt_policy(book)
    invalid = ModelResult("{}", "isolated-model", "stop")
    model = ControlledModel([invalid, invalid])
    assert make_app(client=model).publish("LLM", FIRST)["state"] == "MODEL_FAILED"
    assert len(model.calls) == 2
    policy = book.get_account_policy("LLM", FIRST)
    decision = book.get_strategy_decision("LLM", target_session=FIRST)
    payload = {
        "target_session": FIRST,
        "prior_policy_id": policy["policy_id"],
        "prior_policy_hash": policy["policy_hash"],
        "prior_decision_ref": decision["document"],
        "new_implementation_hash": current_definition("LLM-Daily", book.settings)[
            "implementation_hash"
        ],
        "new_limit": 10,
        "reason": "隔离测试本次明确授权",
    }
    return book, make_app, payload, book.revision_state("LLM")["account_revision"]


def authorize_failed(book, payload, expected_revision):
    return book.authorize_model_retry(
        "LLM",
        payload,
        operation_id="explicit-retry:" + digest(payload),
        expected_revision=expected_revision,
    )


def test_authorized_third_call_freezes_preserves_originals_and_does_not_reopen(strategy_world):
    book, make_app, payload, revision = failed_target(strategy_world)
    previous = book.planning_recovery("LLM", FIRST)["model_attempts"]
    receipt = authorize_failed(book, payload, revision)
    assert receipt["state"] == "APPLIED", receipt
    replay = authorize_failed(book, payload, revision)
    assert replay["state"] == "ALREADY_APPLIED" and replay["commit_id"] == receipt["commit_id"]
    assert book.get_account_policy("LLM", FIRST)["policy_id"] == receipt["policy_id"]
    assert book.get_account_policy("LLM", "2026-11-02")["policy_id"] == receipt["future_policy_id"]
    assert sorted(p["policy_revision"] for p in book.account_policies("LLM")) == [0, 1, 2, 3]
    assert (
        book.get_strategy_decision("LLM", target_session=FIRST)["document"]
        == payload["prior_decision_ref"]
    )
    assert book.no_plan_status("LLM", FIRST) is None
    model = ControlledModel([response(intents=[])])
    result = make_app(client=model).recover("LLM", FIRST)
    assert result["state"] == "FROZEN", result
    assert (
        make_app(client=model).recover("LLM", FIRST)["state"] == "FROZEN" and len(model.calls) == 1
    )
    attempts = book.planning_recovery("LLM", FIRST)["model_attempts"]
    assert [a["attempt_number"] for a in attempts] == [1, 2, 3] and attempts[:2] == previous
    assert book.get_plan("LLM", target_session=FIRST)["no_order_reason"] == "没有新增交易依据"


def test_ten_total_independent_restarts_and_final_no_plan_reason(strategy_world):
    book, make_app, payload, revision = failed_target(strategy_world)
    assert authorize_failed(book, payload, revision)["state"] == "APPLIED"
    model = ControlledModel([ModelResult("{}", "isolated-model", "stop")] * 8)
    assert make_app(client=model).recover("LLM", FIRST)["state"] == "MODEL_FAILED"
    assert make_app(client=model).recover("LLM", FIRST)["state"] == "MODEL_FAILED"
    assert len(model.calls) == 8
    attempts = book.planning_recovery("LLM", FIRST)["model_attempts"]
    assert [a["attempt_number"] for a in attempts] == list(range(1, 11))
    assert book.no_plan_status("LLM", FIRST)["reason"] == "MODEL_FAILED"
    advance(book, FIRST, "09:00:00")
    make_app(client=model).recover("LLM", FIRST)
    assert book.no_plan_status("LLM", FIRST)["reason"] == "MISSED_CUTOFF" and not book.get_plan(
        "LLM", target_session=FIRST
    )


@pytest.mark.parametrize(
    "bad",
    ["prior_policy_hash", "prior_decision_ref", "new_implementation_hash", "cutoff", "revision"],
)
def test_bad_or_late_grant_preserves_failed_target(strategy_world, bad):
    book, _, payload, revision = failed_target(strategy_world)
    payload = deepcopy(payload)
    if bad == "cutoff":
        advance(book, FIRST, "09:00:00")
    elif bad == "revision":
        revision += 1
    elif bad == "prior_decision_ref":
        payload[bad]["content_hash"] = "0" * 64
    else:
        payload[bad] = "0" * 64
    assert authorize_failed(book, payload, revision)["state"] not in {"APPLIED", "ALREADY_APPLIED"}
    assert book.no_plan_status("LLM", FIRST)["reason"] == "MODEL_FAILED"
    assert not book.planning_recovery("LLM", FIRST)["retry_authorization"]


def test_projection_and_parallel_recover_no_extra_claim(strategy_world):
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    from datetime import datetime
    from threading import Event

    from china_stock_sim.ledger.model_retry import pending_retry_projection

    book, make_app, payload, revision = failed_target(strategy_world)
    assert authorize_failed(book, payload, revision)["state"] == "APPLIED"
    with closing(
        sqlite3.connect((book.root / "data/state/ledger.sqlite3").as_uri() + "?mode=ro", uri=True)
    ) as db:
        db.execute("BEGIN")
        view = pending_retry_projection(book.root, db, "LLM", FIRST, book.test_now[0])
        assert view["state"] == "RETRY_AUTHORIZED" and (
            view["attempts_used"],
            view["total_attempt_limit"],
        ) == (2, 10)
        assert not pending_retry_projection(
            book.root, db, "LLM", FIRST, datetime.fromisoformat(FIRST + "T09:00:00+08:00")
        )
    occupied, release = Event(), Event()

    def caller(client, messages, **kwargs):
        occupied.set()
        assert release.wait(5)
        return client.complete(messages, json_mode=True, max_output_tokens=2048)

    model = ControlledModel([response(intents=[])])
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(make_app(client=model, caller=caller).recover, "LLM", FIRST)
        assert occupied.wait(5)
        try:
            competitor = make_app(client=model).recover("LLM", FIRST)
            assert competitor["state"] == "ALREADY_RUNNING", competitor
        finally:
            release.set()
        assert running.result(timeout=15)["state"] == "FROZEN"
    assert (
        len(model.calls) == 1 and len(book.planning_recovery("LLM", FIRST)["model_attempts"]) == 3
    )


def test_other_builtin_model_account_keeps_two_and_cannot_adopt_ten(strategy_world):
    book, _, _ = strategy_world
    for identity, parameters, expected in (
        ("MODEL-PEER", {}, 2),
        ("MODEL-ONE", {"max_attempts_per_target_session": 1}, 1),
    ):
        created = book.create_account(
            {
                "account_id": identity,
                "strategy_id": "LLM-Daily",
                "initial_cash_fen": 1000000,
                "strategy_parameters": parameters,
            },
            operation_id="open:" + identity,
        )
        assert created["state"] == "APPLIED", created
        assert (
            book.get_account_policy(identity, FIRST)["policy"]["parameters"][
                "max_attempts_per_target_session"
            ]
            == expected
        )
        rejected = book.schedule_account_policy(
            identity,
            {
                "effective_session": FIRST,
                "reason": "隔离范围反例",
                "strategy_parameters": {"max_attempts_per_target_session": 10},
            },
            operation_id="peer-limit:" + identity,
            expected_revision=book.revision_state(identity)["account_revision"],
        )
        assert rejected["state"] == "INVALID_INPUT", rejected
        assert (
            book.get_account_policy(identity, FIRST)["policy"]["parameters"][
                "max_attempts_per_target_session"
            ]
            == expected
        )
    rejected = book.create_account(
        {
            "account_id": "MODEL-BAD",
            "strategy_id": "LLM-Daily",
            "initial_cash_fen": 1000000,
            "strategy_parameters": {"max_attempts_per_target_session": 3},
        },
        operation_id="open-bad-limit",
    )
    assert rejected["state"] == "INVALID_INPUT"
    assert (
        book.get_account_policy("LLM", FIRST)["policy"]["parameters"][
            "max_attempts_per_target_session"
        ]
        == 10
    )
