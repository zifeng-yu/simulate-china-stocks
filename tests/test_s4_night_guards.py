"""Isolated future policy, archive and candidate protections."""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from test_strategy_four import CODES, CURRENT, DAY, packet, plan, security, upgraded
from test_strategy_four_application import ACCOUNT, N, env

from china_stock_sim.application.workflow import WorkflowApplication
from china_stock_sim.ledger import account_policies
from china_stock_sim.market.disclosure_store import DisclosureStore

assert env


def test_amendment_requires_current_parent_and_no_decision(env, monkeypatch):
    _, _, _, book, _ = env
    revision = book.revision_state(ACCOUNT)["account_revision"]
    def put(payload, op, rev=revision):
        return book.schedule_account_policy(ACCOUNT, payload, operation_id=op, expected_revision=rev)
    old = book.get_account_policy(ACCOUNT, N)
    payload = {"effective_session": N, "reason": "isolated future adoption"}
    assert put(payload, "base")["state"] == "APPLIED"
    row = book.get_account_policy(ACCOUNT, N)
    assert put(payload, "duplicate")["state"] == "CONFLICT"
    expected = {"policy_id": row["policy_id"], "policy_hash": row["policy_hash"],
                "new_implementation_hash": "a"*64}
    amended = {**payload, "expected_policy": expected, "amend_future_s4": True}
    current = account_policies.current_definition
    monkeypatch.setattr(account_policies, "current_definition",
                        lambda s, cfg: {**current(s, cfg), "implementation_hash": "a"*64})
    assert put(amended, "stale", revision + 1)["state"] == "STALE_ACCOUNT"
    assert put({**amended, "strategy_parameters": {}}, "params")["state"] == "INVALID_INPUT"
    assert put({**amended, "expected_policy": {**expected, "policy_id": old["policy_id"]}},
               "old")["state"] == "CONFLICT"
    result = put(amended, "amend")
    assert result["state"] == "APPLIED"
    assert put(amended, "amend")["state"] == "ALREADY_APPLIED"
    assert put(amended, "again")["state"] == "CONFLICT"
    new = book.get_account_policy(ACCOUNT, N)
    assert new["policy"]["parameters"] == row["policy"]["parameters"]
    assert new["s4_amendment"]["document"] == row["document"]
    assert new["policy_revision"] == row["policy_revision"] + 1


@pytest.mark.parametrize("change", ["eligibility", "quote", "bars"])
def test_defer_market_gap_only_for_verified_ordinary_candidates(change):
    code = CODES[0]
    item = security(upgraded(code))
    if change == "eligibility":
        item["eligibility"] = "UNAVAILABLE"
    elif change == "quote":
        item["quote"] = {"state": "WAITING_DATA"}
    else:
        item["raw_bars"] = []
    result = plan(packet({code: item}))
    assert result.state == "READY" and not result.ordered_intents
    assert result.calculation["exclusions"][0]["disposition"] == "NEW_CANDIDATE_REVIEW_PENDING"
    event = plan(packet({code: security(upgraded(code))})).calculation["proposed_event_changes"][0]
    opened = {**event, "status": "OPEN"}
    assert plan(packet({code: item}, history=(opened,))).state == "WAITING_INPUT"
    item["disclosures"]["data"]["notices"][0]["document"] = None
    assert plan(packet({code: item})).state == "WAITING_INPUT"


def test_reserve_yields_at_cutoff_and_backoff():
    now = datetime.fromisoformat(CURRENT)
    app = SimpleNamespace(scheduled=True, _now=lambda: now, s4_cutoff=now+timedelta(minutes=5))
    assert WorkflowApplication._s4_work_reserve(app) == 60
    app.s4_cutoff = now + timedelta(seconds=13)
    assert WorkflowApplication._s4_work_reserve(app) == 13
    app.s4_backup_retry_at = now + timedelta(seconds=5)
    assert WorkflowApplication._s4_work_reserve(app) == 0
    app.s4_cutoff = now
    assert WorkflowApplication._s4_work_reserve(app) == 0


def test_issuer_refresh_depends_on_own_membership_and_source(tmp_path, monkeypatch):
    store = DisclosureStore(tmp_path)
    old = {"code": CODES[0], "provider": "cninfo", "session": DAY, "fetched_at": DAY+"T18:11:00+08:00",
           "payload": {"source_rows": 1, "start": DAY, "member_ids": ["original"]}}
    day = {**old, "code": "SH", "fetched_at": DAY+"T19:00:00+08:00", "payload": dict(old["payload"])}
    monkeypatch.setattr(store.repo, "select", lambda *a, **kw: [day])
    monkeypatch.setattr(store.repo, "by_ids", lambda ids: [dict(id=i, code=CODES[0], session=DAY) for i in ids])
    assert store.issuer_current(old, CURRENT)
    for ids in ([], ["revision"], ["original", "withdrawal"]):
        day["payload"]["member_ids"] = ids
        assert not store.issuer_current(old, CURRENT)
    day["provider"] = "sse"
    assert not store.issuer_current(old, CURRENT)


def test_amendment_rejected_after_frozen_decision(env, monkeypatch):
    from china_stock_sim.application.strategy_four import StrategyFourApplication

    settings, _, market, book, clock = env
    rev = book.revision_state(ACCOUNT)["account_revision"]
    payload = {"effective_session": N, "reason": "isolated policy"}
    first = book.schedule_account_policy(ACCOUNT, payload, operation_id="first", expected_revision=rev)
    assert first["state"] == "APPLIED"
    w = WorkflowApplication(settings, market=market, ledger=book, clock=clock, test_mode=True)
    app = StrategyFourApplication(settings, market=market, ledger=book, clock=clock)
    original = app.publish(ACCOUNT, N, execution=w.execution)
    assert original["state"] == "FROZEN"
    expected = {"policy_id": first["policy_id"], "policy_hash": first["policy_hash"],
                "new_implementation_hash": "a"*64}
    current = account_policies.current_definition
    monkeypatch.setattr(account_policies, "current_definition",
                        lambda s, cfg: {**current(s, cfg), "implementation_hash": "a"*64})
    receipt = book.schedule_account_policy(ACCOUNT, {**payload, "expected_policy": expected,
        "amend_future_s4": True}, operation_id="later",
        expected_revision=book.revision_state(ACCOUNT)["account_revision"])
    assert receipt["state"] == "CONFLICT"
    assert book.get_plan_header(ACCOUNT, target_session=N)["plan_id"] == original["plan_id"]


def test_refresh_switch_and_withdrawal_preserve_only_current_members(tmp_path, monkeypatch):
    from china_stock_sim.market.disclosure_collect import DisclosureCollector

    c = DisclosureCollector(tmp_path, clock=lambda: datetime.fromisoformat(CURRENT))
    rows = {key: dict(id=key, code=CODES[0], session=DAY,
                       payload=dict(category=kind, code=CODES[0], document_id=key,
                                    published_at=CURRENT, title=key))
            for key, kind in (("old", "REPORT"), ("amend", "CORRECTION"), ("withdraw", "WITHDRAWAL"))}
    proof = dict(session=DAY, payload=dict(start=DAY, source_rows=1, member_ids=["old"]))
    def select(kind, **kw):
        if kind == "disclosure":
            return list(rows.values())
        return [proof] if kw["code"] == "SH" else []
    monkeypatch.setattr(c.repo, "select", select)
    monkeypatch.setattr(c.repo, "by_ids", lambda ids: [rows[i] for i in ids])
    for key in ("old", "amend", "withdraw", "old"):
        proof["payload"]["member_ids"] = [key]
        assert [r["id"] for r in c._notices(DAY, DAY)] == [key]
