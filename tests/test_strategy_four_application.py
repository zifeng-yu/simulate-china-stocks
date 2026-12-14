"""S4 application acceptance using isolated public provider and ledger contracts."""

import json
import shutil
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from china_stock_sim.application.execution import ExecutionApplication
from china_stock_sim.application.strategy_four import StrategyFourApplication, evaluate
from china_stock_sim.common.evidence_objects import put_blob
from china_stock_sim.common.policies import policy_digest
from china_stock_sim.common.strategy_four_market import (
    MarketProjection,
    _financial_checks,
    assemble_market,
)
from china_stock_sim.config import load_settings
from china_stock_sim.ledger.evidence import document
from china_stock_sim.ledger.service import LedgerService
from china_stock_sim.ledger.store import initialize
from china_stock_sim.ledger.strategy_four_planning import project_resources, resume
from china_stock_sim.market.contracts import DataResult
from china_stock_sim.market.disclosure_text import EXTRACTOR_VERSION
from china_stock_sim.market.repository import MarketRepository
from china_stock_sim.market.service import MarketDataService

ROOT = Path(__file__).resolve().parents[1]
D, N, CODE = "2026-11-20", "2026-11-23", "SH600491"
NOW = "2026-11-22T20:00:00+08:00"
ACCOUNT = "ISOLATED-S4"


def cash_field(low, high=None, previous=None):
    row = {
        "unit": "CNY",
        "precision": "POINT" if high is None else "RANGE",
        "lower": str(low),
        "upper": str(low if high is None else high),
        "basis": "YEAR_TO_DATE",
    }
    if previous is not None:
        row["previous_year"] = str(previous)
    return row


def public_notice(repo, day, identity, category, *, net, recurring, revenue=None):
    fields = {
        "net_profit": cash_field(*net) if isinstance(net, tuple) else cash_field(net),
        "recurring_profit": cash_field(recurring),
    }
    if revenue:
        fields["revenue"] = cash_field(revenue[0], previous=revenue[1])
    body = {
        "code": CODE,
        "date": day,
        "document_id": "cn:" + identity,
        "source": "cninfo",
        "title": "公司2026年前三季度" + ("业绩预告" if category == "FORECAST" else "报告"),
        "category": category,
        "published_at": day + "T00:00:00+08:00",
        "publication_precision": "DATE",
        "available_at": day + "T19:00:00+08:00",
        "explicit_related": None,
        "attachment_path": f"finalpage/{day}/{identity}.pdf",
        "issuer_id": "gssh0600491",
    }
    origin = {"provider": "cninfo", "fetched_at": body["available_at"], "fixture": identity}
    observation = repo.put("disclosure", [body], origin, key_fields=["code", "document_id"])[0]
    pdf = put_blob(
        repo.root, b"%PDF-1.0 fixture " + identity.encode(), max_bytes=64, encoding="bytes+zlib"
    )
    repo.put(
        "disclosure_document",
        [
            {
                "code": CODE,
                "date": day,
                "document_id": body["document_id"],
                "category": category,
                "catalog_observation_id": observation,
                "period_end": "2026-09-30",
                "financial_context": {
                    "scope": "CONSOLIDATED",
                    "restatement": "UNSTATED",
                    "review_reason": None,
                },
                "fields": fields,
                "parse_state": "TEXT_FIELDS",
                "extractor_version": EXTRACTOR_VERSION,
                "pdf": pdf,
                "available_at": body["available_at"],
            }
        ],
        {**origin, "disclosure_blob": pdf},
        key_fields=["code", "document_id"],
    )
    return observation


def complete(repo, identity, start, end, members=(), available=NOW):
    repo.put(
        "disclosure_coverage",
        [
            {
                "code": identity,
                "start": start,
                "date": end,
                "complete": True,
                "member_ids": list(members),
                "available_at": available,
            }
        ],
        {"provider": "cninfo", "fetched_at": available, "test_scope": identity},
        key_fields=["code", "date", "start"],
    )


def market_facts(root, report_net=120, *, report_day=D, earlier_complete=True, prior_session_only=False):
    repo = MarketRepository(root)
    base = date(2026, 5, 1)
    dates = [(base + timedelta(days=i)) for i in range(212)]
    repo.put(
        "calendar",
        [{"date": d.isoformat(), "is_trading_day": str(int(d.weekday() < 5))} for d in dates],
        {"provider": "fixture-calendar", "fetched_at": "2026-06-01T00:00:00+08:00"},
        key_fields=["date"],
    )
    days = [d.isoformat() for d in dates if d.weekday() < 5 and d.isoformat() <= D][-20:]
    meta = {
        "code": CODE,
        "name": "独立资格样本",
        "listed": "2020-01-01",
        "board": "沪市主板",
        "source_status": 1,
        "eligibility_known": True,
        "date": D,
    }
    source = {"provider": "fixture", "fetched_at": D + "T19:00:00+08:00"}
    if not prior_session_only:
        repo.put("security", [meta], source)
    bar = dict(
        open="10",
        high="10",
        low="10",
        close="10",
        preclose="10",
        tradestatus=1,
        volume="9000000",
        amount="90000000",
        isST=0,
        adjustflag=3,
    )
    repo.put("bar", [{**bar, "code": CODE, "date": d} for d in days if not prior_session_only or d != D], source)
    repo.put("index", [{**bar, "code": "SH000300", "date": d} for d in days], source)
    repo.put(
        "coverage",
        [
            {
                "code": CODE,
                "start": days[0],
                "end": days[-2] if prior_session_only else D,
                "date": days[-2] if prior_session_only else D,
                "purpose": "events",
                "complete": True,
            }
        ],
        source,
    )
    new = public_notice(repo, report_day, "12", "REPORT", net=report_net, recurring=45, revenue=(130, 100))
    old = public_notice(repo, "2026-10-22", "11", "FORECAST", net=(90, 100), recurring=25)
    complete(repo, CODE, "2025-07-06", "2026-11-21" if prior_session_only else "2026-11-22", (new, old))
    assert (date.fromisoformat("2026-11-18") - timedelta(days=500)).isoformat() == "2025-07-06"
    for market in ("SH", "SZ"):
        for day in ("2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20", "2026-11-21", "2026-11-22"):
            if earlier_complete or day >= "2026-11-18" or market == "SH":
                complete(repo, market, day, day, (new,) if market == "SH" and day == report_day else ())
    return repo


@pytest.fixture
def env(tmp_path, request):
    (tmp_path / "configs").mkdir()
    for name in ("default.toml", "execution_rules.toml", "preparation.toml"):
        shutil.copyfile(ROOT / "configs" / name, tmp_path / "configs" / name)
    settings = load_settings(tmp_path)
    fixture_settings = getattr(request, "param", 120)
    repo = market_facts(tmp_path, **fixture_settings) if isinstance(fixture_settings, dict) else market_facts(tmp_path, fixture_settings)
    provider = MarketDataService(tmp_path)

    def clock():
        return datetime.fromisoformat(NOW)

    book = LedgerService(settings, market=provider, clock=clock, test_mode=True)
    initialize(settings, recorded_at=NOW)
    created = book.create_account(
        {"account_id": ACCOUNT, "strategy_id": "S4", "initial_cash_fen": 10_000_000},
        operation_id="fixture-new",
    )
    assert created["state"] == "APPLIED", created
    enabled = book.activate_simulation(
        ACCOUNT,
        {"target_session": N},
        operation_id="fixture-activate",
        expected_revision=created["account_revision"],
    )
    assert enabled["state"] == "APPLIED", enabled
    return settings, repo, provider, book, clock


@pytest.fixture
def app(env):
    settings, _, market, book, clock = env
    return StrategyFourApplication(settings, market=market, ledger=book, clock=clock)


@pytest.fixture
def execution(env):
    settings, _, market, book, clock = env
    return ExecutionApplication(settings, market=market, ledger=book, clock=clock, test_mode=True)


def test_real_public_read_interfaces_replay_and_proposal_without_writes(env, app):
    settings, _, _, book, _ = env
    originals = {
        p.relative_to(settings.root): p.read_bytes()
        for p in (settings.root / "data").rglob("*")
        if p.is_file()
    }
    result = app.preview(ACCOUNT, N, include_input=True)
    assert result["state"] == "PREVIEW_READY", [
        (record["method"], record["result"]["state"], record["result"]["issues"])
        for record in result.get("input_bundle", {}).get("data_evidence", [])
        if record["result"]["state"] != "READY"
    ]
    assert result["proposal_preview"]["ordered_intents"][0]["code"] == CODE
    assert result["proposal_preview"]["ordered_intents"][0]["limit_price"] == "10.10"
    data = result["input_bundle"]
    assert data["strategy_four"]["selected_new_issuers"] == [CODE]
    assert data["context"]["securities"][CODE]["eligibility"] == "READY"
    assert data["context"]["securities"][CODE]["quote"]["price_ceiling"] == "11.00"
    assert {q["kwargs"]["knowledge_cutoff"] for q in data["data_evidence"]} == {NOW}
    assert not any(
        q["method"] == "pool" or q["method"] == "prices" and q["kwargs"]["end"] > D
        for q in data["data_evidence"]
    )
    assert evaluate(data, result["input_hash"]) == {
        k: v for k, v in result.items() if k != "input_bundle"
    }
    assert app.preview(ACCOUNT, N, include_input=True) == result
    mutated = deepcopy(data)
    mutated["context"]["account"]["available_cash_fen"] += 1
    assert (
        evaluate(mutated, result["input_hash"])["reasons"][0]["kind"] == "FIXED_INPUT_HASH_MISMATCH"
    )
    afterwards = {
        p.relative_to(settings.root): p.read_bytes()
        for p in (settings.root / "data").rglob("*")
        if p.is_file()
    }
    assert originals == afterwards and book.get_plan_header(ACCOUNT, target_session=N) is None


def test_account_and_kp_guards_happen_before_new_market_reads(app):
    assert app.preview("S1", N)["reasons"][0]["kind"] == "ACCOUNT_NOT_S4"
    assert (
        app.preview(ACCOUNT, N, knowledge_cutoff="2026-11-22T19:59:59+08:00")["reasons"][0]["kind"]
        == "ACCOUNT_SNAPSHOT_AFTER_CUTOFF"
    )
    assert (
        app.preview(ACCOUNT, N, knowledge_cutoff=N + "T08:00:00+08:00")["reasons"][0]["kind"]
        == "FUTURE_KNOWLEDGE_CUTOFF"
    )
    app.clock = lambda: datetime.fromisoformat(N + "T09:00:00+08:00")
    assert app.preview(ACCOUNT, N)["state"] == "MISSED_CUTOFF"


def test_account_change_during_assembly_discards_proposal(env, app, monkeypatch):
    _, _, _, book, _ = env
    original = book.account_state
    monkeypatch.setattr(
        book, "account_state", lambda *a, **kw: {**original(*a, **kw), "account_revision": 99}
    )
    result = app.preview(ACCOUNT, N)
    assert (
        result["reasons"][0]["kind"] == "ACCOUNT_CHANGED_RETRY" and "proposal_preview" not in result
    )


def test_deadline_passed_during_preview_discards_result(env):
    settings, _, market, book, clock = env
    ticks = iter([clock(), clock(), clock(), datetime.fromisoformat(N + "T09:00:00+08:00")])
    result = StrategyFourApplication(
        settings, market=market, ledger=book, clock=lambda: next(ticks)
    ).preview(ACCOUNT, N, include_input=True)
    assert result == {"state": "MISSED_CUTOFF", "reasons": [{"kind": "MISSED_CUTOFF"}]}


def test_truncated_market_coverage_prevents_new_buys(env, app, monkeypatch):
    _, _, market, _, _ = env
    prior = market.disclosures

    def change(**kw):
        result = prior(**kw)
        return (
            DataResult("PARTIAL", result.data, observation_ids=result.observation_ids)
            if kw.get("market") == "SZ"
            else result
        )

    monkeypatch.setattr(market, "disclosures", change)
    result = app.preview(ACCOUNT, N)
    assert result["state"] == "WAITING_INPUT"
    assert {"kind": "DISCOVERY_COVERAGE_PENDING"} in result["reasons"]
    assert not result["decision"]["ordered_intents"]


def test_projection_reconciles_cash_and_only_deducts_one_sell_reservation():
    snapshot = {
        "account": {
            "cash_fen": 50000,
            "reserved_cash_fen": 10000,
            "available_cash_fen": 39000,
            "tax_reserved_fen": 1000,
            "positions": [
                {
                    "code": CODE,
                    "total_shares": 200,
                    "sellable_shares": 70,
                    "reserved_shares": 80,
                    "lots": [
                        {"code": CODE, "quantity": 150, "sellable_date": N},
                        {"code": CODE, "quantity": 50, "sellable_date": "2026-11-24"},
                    ],
                }
            ],
        },
        "orders": [
            {
                "code": CODE,
                "order_id": "s",
                "side": "SELL",
                "quantity": 80,
                "status": "PENDING",
                "reserved_shares": 80,
                "reserved_cash_fen": 0,
            },
            {
                "code": "SZ000001",
                "order_id": "b",
                "side": "BUY",
                "quantity": 100,
                "status": "WAITING_DATA",
                "reserved_shares": 0,
                "reserved_cash_fen": 10000,
            },
        ],
    }
    positions, pending = project_resources(snapshot, N)
    assert positions[0]["sellable_shares"] == 150
    assert next(r for r in pending if r["side"] == "SELL")["remaining_shares"] == 80
    snapshot["account"]["reserved_cash_fen"] = 9000
    with pytest.raises(ValueError, match="现金预留"):
        project_resources(snapshot, N)


def frozen_fixture(root, draft):
    inputs = draft["input_bundle"]
    policy = inputs["context"]["policy"]
    implementation_hash = inputs["definition"]["implementation_hash"]
    original = {
        "schema_version": 1,
        "decision_id": "d",
        "account_policy": policy,
        "strategy_implementation_hash": implementation_hash,
        "input_bundle": inputs,
        "proposal": draft["proposal_preview"],
        "calculation": draft["decision"]["calculation"],
    }
    ref = {
        "decision_id": "d",
        "account_policy_id": policy["policy_id"],
        "input_hash": draft["input_hash"],
        "account_policy_hash": policy_digest(policy),
        "strategy_implementation_hash": implementation_hash,
        "decision_core": document(root, "strategy", original),
    }
    return {
        "plan_id": "p",
        "plan_hash": "frozen-hash",
        "account_id": ACCOUNT,
        "target_session": N,
        "strategy_id": "S4",
        "strategy_version": policy["strategy_version"],
        "provenance_mode": "STRATEGY",
        "frozen_at": NOW,
        "input_cutoff": NOW,
        "decision_ref": ref,
        "order_ids": ["o"],
    }


@pytest.mark.parametrize("filled", [False, True])
def test_cross_day_requires_exact_frozen_origin_and_real_fill(env, app, filled, monkeypatch):
    settings, _, _, _, _ = env
    draft = app.preview(ACCOUNT, N, include_input=True)
    assert draft["state"] == "PREVIEW_READY", draft.get("reasons")
    plan = frozen_fixture(settings.root, draft)
    ref = plan["decision_ref"]
    quantity = draft["proposal_preview"]["ordered_intents"][0]["quantity"]
    order = {
        "order_id": "o",
        "plan_id": "p",
        "code": CODE,
        "side": "BUY",
        "target_session": N,
        "quantity": quantity,
        "limit_price": "10.10",
        "status": "FILLED" if filled else "NOT_FILLED",
    }
    treated = datetime.fromisoformat("2026-11-23T21:00:00+08:00")
    fill = {**order, "processed_at": treated.isoformat(), "effective_date": N}
    holding = {"code": CODE, "lots": [{"source_order_id": "o", "code": CODE, "quantity": quantity}]}
    snapshot = {
        "plans": [plan],
        "orders": [order],
        "fills": [fill] if filled else [],
        "account": {"account_id": ACCOUNT, "positions": [holding] if filled else []},
    }

    class PriorRead:
        def get_plan(self, account, *, target_session):
            assert account == ACCOUNT and target_session == N
            return plan

        def get_strategy_decision_binding(self, account, *, decision_id):
            assert account == ACCOUNT and decision_id == "d"
            return {"state": "FROZEN", "plan_id": "p", "decision_ref": ref}

    prior = PriorRead()
    result = resume(prior, settings.root, snapshot, "2026-11-24", N, treated)
    event = result["entry_history"][0]
    assert event["first_buy_limit"] == "10.10"
    if filled:
        assert event["status"] == "FILLED" and result["holding_theses"][CODE]["entry_session"] == N
        snapshot["fills"] = []
        with pytest.raises(ValueError, match="成交证明"):
            resume(PriorRead(), settings.root, snapshot, "2026-11-24", N, treated)
    else:
        assert event["status"] == "OPEN" and not result["holding_theses"]
        order["limit_price"] = "10.11"
        with pytest.raises(ValueError, match="对应续办事件"):
            resume(prior, settings.root, snapshot, "2026-11-24", N, treated)

    monkeypatch.setattr(
        prior, "get_strategy_decision_binding", lambda *_a, **_kw: {"state": "SAVED"}
    )
    with pytest.raises(ValueError, match="已冻结策略决策"):
        resume(prior, settings.root, snapshot, "2026-11-24", N, treated)


def test_frozen_target_reuses_verified_original_after_cutoff(env, app, monkeypatch):
    settings, _, market, book, _ = env
    draft = app.preview(ACCOUNT, N, include_input=True)
    plan = frozen_fixture(settings.root, draft)
    ref = plan["decision_ref"]
    monkeypatch.setattr(book, "get_plan_header", lambda *a, **kw: plan)
    monkeypatch.setattr(book, "get_plan", lambda *a, **kw: plan)
    monkeypatch.setattr(
        book,
        "get_strategy_decision_binding",
        lambda *a, **kw: {"state": "FROZEN", "plan_id": "p", "decision_ref": ref},
    )

    def forbidden(*_a, **_kw):
        pytest.fail("Already frozen targets must not assemble new market evidence.")

    monkeypatch.setattr(market, "calendar_operation", forbidden)
    monkeypatch.setattr(book, "report_snapshot", forbidden)
    app.clock = lambda: datetime.fromisoformat(N + "T09:01:00+08:00")
    result = app.preview(ACCOUNT, N, include_input=True)
    assert result == {
        "state": "FROZEN",
        "scope": "S4_READ_ONLY_PREVIEW",
        "account_id": ACCOUNT,
        "target_session": N,
        "plan_id": "p",
        "plan_hash": "frozen-hash",
    }


def test_proved_risk_can_produce_sell_with_incomplete_discovery(env, app, monkeypatch):
    _, repo, market, book, _ = env
    draft = app.preview(ACCOUNT, N, include_input=True)
    state = draft["decision"]["calculation"]["strategy_four_event_state"]
    event = {**state["entry_history"][0], "status": "FILLED"}
    opened = "2026-11-20"
    risk_notice(repo, "2026-11-21", "cn:13", "关于收到终止上市决定的公告", b"%PDF-1.0 risk fixture")
    original = draft["input_bundle"]["context"]
    original_snapshot = book.report_snapshot(ACCOUNT, N, mode="recent")
    position = {
        "code": CODE,
        "total_shares": 500,
        "sellable_shares": 500,
        "reserved_shares": 0,
        "lots": [{"code": CODE, "quantity": 500, "sellable_date": N}],
    }
    account = {**original_snapshot["account"], "positions": [position]}
    final = {
        "session": D,
        "accounting_status": "COMPLETE",
        "valuation_status": "FINAL",
        "net_assets_fen": 10000000,
    }
    monkeypatch.setattr(
        book,
        "report_snapshot",
        lambda *a, **k: {**original_snapshot, "account": account, "statements": [final]},
    )
    event_state = {
        "entry_history": [event],
        "holding_theses": {CODE: {**event, "entry_session": opened}},
        "prior_plan": {"input_cutoff": original["input_cutoff"]},
    }
    monkeypatch.setattr(
        "china_stock_sim.ledger.strategy_four_planning.resume", lambda *a: event_state
    )
    previous = market.disclosures

    def incomplete(**kw):
        value = previous(**kw)
        return (
            DataResult("PARTIAL", value.data, observation_ids=value.observation_ids)
            if kw.get("market") == "SZ"
            else value
        )

    monkeypatch.setattr(market, "disclosures", incomplete)
    result = app.preview(ACCOUNT, N)
    assert result["state"] == "PREVIEW_READY", result.get("reasons")
    assert result["proposal_preview"]["ordered_intents"] == [
        {
            "order_index": 0,
            "code": CODE,
            "side": "SELL",
            "quantity": 500,
            "limit_price": "9.70",
            "reason": "MAJOR_RISK",
            "budget_fen": None,
            "sell_fraction": None,
        }
    ]
    assert not result["decision"]["calculation"]["discovery_complete"]


def test_market_hydration_keeps_priority_and_caps_new_issuers(env, monkeypatch):
    settings, _, market, _, clock = env
    market_query = market.disclosures
    candidate_codes = [f"SH600{i:03d}" for i in range(11)]
    pending, held, active = candidate_codes[:3]

    def expanded(**kw):
        data = market_query(**kw)
        if kw.get("market") == "SH":
            rows = [
                {
                    "code": code,
                    "category": "REPORT",
                    "published_at": D + "T19:00:00+08:00",
                    "document_id": str(index),
                }
                for index, code in enumerate(candidate_codes[1:])
            ]
            rows.append({**rows[0], "code": "SH600099", "document_id": "99"})
            return DataResult(
                "READY", {**data.data, "notices": rows}, observation_ids=data.observation_ids
            )
        return data

    monkeypatch.setattr(market, "disclosures", expanded)
    from china_stock_sim.common.policies import load_policy_bundle

    rules = load_policy_bundle(
        settings.root / "configs/execution_rules.toml",
        target_session=N,
        knowledge_cutoff=NOW,
        execution_policy=settings.raw["execution"],
        fee_policy=settings.raw["fees"],
    )
    projection = MarketProjection(market, clock())
    result = assemble_market(
        projection,
        N,
        D,
        [{"code": held}],
        [{"code": pending}],
        {"entry_history": [{"code": active, "status": "OPEN"}]},
        rules,
    )
    assert len(result["selected_new_issuers"]) == 8
    assert set(result["securities"]) == {pending, held, active, *result["selected_new_issuers"]}
    security_queries = [
        item["kwargs"]["code"] for item in projection.evidence if item["method"] == "security"
    ]
    assert security_queries == [pending, held, active, *result["selected_new_issuers"]]


def test_source_only_risk_title_and_unconfirmed_accounting_do_not_become_facts():
    row = {
        "observation_id": "r",
        "category": "RISK",
        "code": CODE,
        "available_at": NOW,
        "document": {
            "catalog_observation_id": "r",
            "available_at": NOW,
            "source_excerpt": "公司风险提示公告",
        },
    }
    result = DataResult("READY", {"notices": [row]}, observation_ids=("r",))
    checks = _financial_checks(result, [], {}, datetime.fromisoformat(NOW))
    assert "holding_effect" not in checks["r"] and "accounting_basis" not in checks["r"]
    row["document"]["source_excerpt"] = "若公司收到交易所终止上市决定，将另行公告。"
    assert (
        "holding_effect" not in _financial_checks(result, [], {}, datetime.fromisoformat(NOW))["r"]
    )
    row["document"]["source_excerpt"] = "公司已收到交易所终止上市决定。"
    checks = _financial_checks(result, [], {}, datetime.fromisoformat(NOW))
    assert checks["r"]["holding_effect"] == "MAJOR_RISK"


def test_input_json_cli_replays_without_current_account(env, app, monkeypatch):
    from china_stock_sim.strategies.cli import execute

    settings, _, _, _, _ = env
    report = app.preview(ACCOUNT, N, include_input=True)
    assert report["state"] == "PREVIEW_READY"
    (settings.root / "fixed.json").write_text(json.dumps(report), encoding="utf-8")

    def forbidden(*_a, **_kw):
        pytest.fail("Fixed input must not load current settings or market state.")

    monkeypatch.setattr("china_stock_sim.strategies.cli.load_settings", forbidden)
    from argparse import Namespace

    replay, status = execute(
        Namespace(command="strategy-four-evaluate", input="fixed.json"), settings.root
    )
    assert status == 0 and replay["proposal_preview"] == report["proposal_preview"]


def test_publish_creates_a_real_pool_independent_frozen_plan(env, app, execution, monkeypatch):
    _, _, market, book, _ = env

    def forbidden(*_a, **_kw):
        pytest.fail("S4 must not read a monthly pool")

    monkeypatch.setattr(market, "pool", forbidden)
    result = app.publish(ACCOUNT, N, execution=execution)
    assert result["state"] == "FROZEN", result
    frozen = book.get_plan(ACCOUNT, target_session=N)
    assert frozen["target_pool_evidence"] == {}
    assert frozen["orders"][0]["code"] == CODE
    assert frozen["orders"][0]["limit_price"] == "10.10"
    assert book.account_state(ACCOUNT, N)["reserved_cash_fen"] == frozen["buy_budget_fen"] > 0
    assert app.publish(ACCOUNT, N, execution=execution) == {
        "state": "FROZEN",
        "plan_id": frozen["plan_id"],
        "replayed": True,
    }


def add_execution_day(repo, day, *, opening="10", closing="10"):
    stamp = day + "T19:00:00+08:00"
    source = {"provider": "fixture", "fetched_at": stamp}
    volume = 9000000
    bar = dict(
        open=opening,
        high=max(opening, closing, key=Decimal),
        low=min(opening, closing, key=Decimal),
        close=closing,
        preclose="10",
        tradestatus=1,
        volume=volume,
        amount=str(Decimal(closing) * volume),
        isST=0,
        adjustflag=3,
    )
    repo.put("bar", [{**bar, "code": CODE, "date": day}], source)
    repo.put("index", [{**bar, "code": "SH000300", "date": day}], source)
    repo.put(
        "coverage",
        [
            {
                "code": CODE,
                "start": "2026-10-20",
                "end": day,
                "date": day,
                "purpose": "events",
                "complete": True,
            }
        ],
        source,
    )


def risk_notice(repo, day, identity, title, pdf_bytes):
    stamp = day + "T19:00:00+08:00"
    risk = {
        "code": CODE,
        "date": day,
        "document_id": identity,
        "category": "RISK",
        "source": "cninfo",
        "available_at": stamp,
        "published_at": stamp,
        "publication_precision": "TIME",
        "title": title,
        "explicit_related": None,
    }
    source = {"provider": "cninfo", "fetched_at": stamp}
    notice = repo.put("disclosure", [risk], source, key_fields=["code", "document_id"])[0]
    pdf = put_blob(repo.root, pdf_bytes, max_bytes=64, encoding="bytes+zlib")
    repo.put(
        "disclosure_document",
        [
            {
                **risk,
                "catalog_observation_id": notice,
                "parse_state": "TEXT_ONLY",
                "source_excerpt": "公司已收到交易所终止上市决定。",
                "pdf": pdf,
            }
        ],
        {**source, "disclosure_blob": pdf},
        key_fields=["code", "document_id"],
    )
    return notice, pdf


def add_late_risk(repo):
    stamp = N + "T19:00:00+08:00"
    notice, pdf = risk_notice(repo, N, "cn:23", "收到终止上市决定", b"%PDF-1.0 late risk fixture")
    for venue in ("SH", "SZ"):
        complete(repo, venue, N, N, (notice,) if venue == "SH" else (), stamp)
    complete(repo, CODE, "2026-11-19", N, (notice,), stamp)
    return pdf


def test_s4_real_buy_then_risk_sell_closes_and_restores(env):
    settings, repo, market, _, _ = env
    today = datetime.fromisoformat(NOW)

    def clock():
        return today

    book = LedgerService(settings, market=market, clock=clock, test_mode=True)
    app = StrategyFourApplication(settings, market=market, ledger=book, clock=clock)
    execution = ExecutionApplication(
        settings, market=market, ledger=book, clock=clock, test_mode=True
    )
    legacy = {name: book.get_account_policy(name, N) for name in ("S1", "S1-LT", "LLM")}
    buy = app.publish(ACCOUNT, N, execution=execution)
    assert buy["state"] == "FROZEN", buy
    original = book.get_plan(ACCOUNT, target_session=N)
    assert len(original["orders"]) == 1

    add_execution_day(repo, N)
    pdf = add_late_risk(repo)
    today = datetime.fromisoformat(N + "T21:00:00+08:00")
    again = app.publish(ACCOUNT, N, execution=execution)
    assert again["state"] == "FROZEN" and again["plan_id"] == buy["plan_id"]
    assert book.get_plan(ACCOUNT, target_session=N) == original
    diagnostics = execution.match(ACCOUNT, buy["plan_id"])
    assert diagnostics["results"][0]["state"] == "SIMULATED_FILL", {
        k: v
        for k, v in diagnostics["results"][0].items()
        if k in {"reason", "required_inputs", "detail"}
    }
    settled = execution.settle(ACCOUNT, buy["plan_id"], operation_id="s4-test-buy")
    assert settled["state"] == "APPLIED" and settled["completion_status"] == "COMPLETE", [
        (r.get("state"), r.get("reason"), r.get("reason_code"), r.get("details"))
        for r in settled.get("results", [])
    ] or settled.get("receipts")
    assert book.orders(ACCOUNT, plan_id=buy["plan_id"])["rows"][0]["status"] == "FILLED"
    assert book.account_state(ACCOUNT, N)["positions"][0]["sellable_shares"] == 0
    assert (
        execution.settle(ACCOUNT, buy["plan_id"], operation_id="s4-test-buy")["submission_status"]
        == "UNCHANGED"
    )
    revision = book.account_state(ACCOUNT, N)["account_revision"]
    closure = book.close_session(
        ACCOUNT, {"session": N}, operation_id="s4-test-close-buy", expected_revision=revision
    )
    assert closure["state"] == "APPLIED", closure
    first_nav = book.daily_statement(ACCOUNT, N)
    assert first_nav["valuation_status"] == "FINAL", first_nav

    target = "2026-11-24"
    sell = app.publish(ACCOUNT, target, execution=execution)
    assert sell["state"] == "FROZEN", sell
    sell_plan = book.get_plan(ACCOUNT, target_session=target)
    assert len(sell_plan["orders"]) == 1
    sale = sell_plan["orders"][0]
    assert (sale["side"], sale["reason"], sale["limit_price"]) == ("SELL", "MAJOR_RISK", "9.70")
    assert sale["quantity"] == original["orders"][0]["quantity"]
    assert (
        book.account_state(ACCOUNT, target)["positions"][0]["reserved_shares"] == sale["quantity"]
    )

    add_execution_day(repo, target, opening="9.80", closing="9.80")
    today = datetime.fromisoformat(target + "T21:00:00+08:00")
    sold = execution.settle(ACCOUNT, sell["plan_id"], operation_id="s4-test-sell")
    assert sold["state"] == "APPLIED" and sold["completion_status"] == "COMPLETE", [
        (r.get("state"), r.get("reason"), r.get("reason_details")) for r in sold.get("results", [])
    ] or sold.get("receipts")
    state = book.account_state(ACCOUNT, target)
    assert not state["positions"] and state["reserved_cash_fen"] == 0
    closure = book.close_session(
        ACCOUNT,
        {"session": target},
        operation_id="s4-test-close-sell",
        expected_revision=state["account_revision"],
    )
    assert closure["state"] == "APPLIED", closure
    end_nav = book.daily_statement(ACCOUNT, target)
    assert (
        end_nav["valuation_status"] == "FINAL"
        and end_nav["net_assets_fen"] < first_nav["net_assets_fen"]
    )
    assert {name: book.get_account_policy(name, N) for name in legacy} == legacy

    archive = book.backup(label="manual")
    assert archive["state"] == "COMPLETE", archive
    verified = book.verify_backup(archive["backup_id"])
    assert verified["state"] == "READY", verified
    restored_root = settings.root / "restored"
    restored = book.restore_backup(archive["backup_id"], restored_root)
    assert restored["state"] == "RESTORED_AUDIT_PARTIAL" and restored["market_archive_required"]
    pdf_path = pdf["_evidence_ref"]["path"]
    assert (restored_root / pdf_path).read_bytes() == (settings.root / pdf_path).read_bytes()
    restored_index = MarketRepository(restored_root)
    with repo.connection() as source, restored_index.connection(write=True) as destination:
        source.backup(destination)
    restored_book = LedgerService(
        load_settings(restored_root), market=MarketDataService(restored_root)
    )
    assert restored_book.get_plan(ACCOUNT, target_session=target) == sell_plan
    assert restored_book.daily_statement(ACCOUNT, target) == end_nav
    assert restored_book.get_strategy_decision(ACCOUNT, target_session=target)["state"] == "FROZEN"
    terminal = restored_book.terminal_execution_status(ACCOUNT, sell["plan_id"])
    assert terminal["state"] == "READY", terminal
    audit = restored_book.audit_status(ACCOUNT)
    assert audit["state"] == "READY", {k: v for k, v in audit.items() if k != "accounts"}
    archived_pdf = (
        settings.root / "data/backups/ledger" / archive["backup_id"] / "evidence" / pdf_path
    )
    damaged = archived_pdf.with_suffix(".damaged")
    damaged.write_bytes(b"changed archive member")
    damaged.replace(archived_pdf)
    assert book.verify_backup(archive["backup_id"])["state"] == "INTEGRITY_ERROR"
    assert (settings.root / pdf_path).read_bytes() == (restored_root / pdf_path).read_bytes()


@pytest.mark.parametrize("env", [95], indirect=True)
def test_no_signal_freezes_an_explained_empty_plan(env, app, execution):
    _, _, _, book, _ = env
    result = app.publish(ACCOUNT, N, execution=execution)
    assert result["state"] == "FROZEN", result
    frozen = book.get_plan(ACCOUNT, target_session=N)
    assert frozen["status"] == "EMPTY"
    assert frozen["no_order_reason"] == "NO_ACTIONABLE_TARGETS"
    assert not frozen["orders"] and frozen["buy_budget_fen"] == 0


def test_direct_ledger_freeze_rejects_modified_s4_envelope_and_manual_mode(env, app, execution):
    from china_stock_sim.common.wire import to_wire

    _, _, _, book, _ = env

    class DelayedFreeze:
        def freeze(self, *_a, **_kw):
            return {"state": "BUSY"}

    assert app.publish(ACCOUNT, N, execution=DelayedFreeze())["state"] == "BUSY"
    proposed = book.get_strategy_decision(ACCOUNT, target_session=N)
    assert proposed["state"] == "PROPOSED"
    valid = execution.validate(proposed["proposal"])
    assert valid["status"] == "VALID", valid.get("issues")
    envelope = to_wire(valid["plan_envelope"])
    altered = {**envelope, "target_pool_evidence": {"scope": "intrusion"}}
    revision = book.account_state(ACCOUNT, N)["account_revision"]
    result = book.freeze_plan(
        ACCOUNT, altered, operation_id="changed-envelope", expected_revision=revision
    )
    assert result["state"] == "INTEGRITY_ERROR" and "与执行复验结果不符" in result["reason"]
    manual = {"target_session": N, "provenance_mode": "MANUAL"}
    result = book.freeze_plan(
        ACCOUNT, manual, operation_id="reject-manual", expected_revision=revision
    )
    assert result["state"] == "INVALID_INPUT" and "已登记" in result["reason"]
    assert not book.get_plan_header(ACCOUNT, target_session=N)
    result = app.publish(ACCOUNT, N, execution=execution)
    assert result["state"] == "FROZEN", result


def test_ledger_checks_disclosure_truth_even_with_matching_forged_hash(env, app):
    settings, _, _, book, _ = env
    result = app.preview(ACCOUNT, N, include_input=True)
    bundle = deepcopy(result["input_bundle"])
    notices = bundle["disclosure_evidence"][0]["result"]["data"]["notices"]
    notices[0]["title"] = "改写的公告"
    identity = policy_digest(bundle)
    rerun = evaluate(bundle, identity)
    assert rerun["state"] == "PREVIEW_READY", rerun.get("reasons")
    proposal = rerun["proposal_preview"]
    proposal.pop("decision_ref")
    revision = bundle["account_revision"]
    prepared = book.prepare_strategy_decision(
        ACCOUNT,
        {
            "target_session": N,
            "market_as_of": D,
            "input_cutoff": proposal["input_cutoff"],
            "input_bundle": bundle,
            "input_hash": identity,
            "expected_sequence": 0,
        },
        operation_id="s4-forged-prepare",
        expected_revision=revision,
    )
    assert prepared["state"] == "APPLIED", prepared
    row = book.get_strategy_decision(ACCOUNT, target_session=N)
    core = {
        "schema_version": 1,
        "decision_id": row["decision_id"],
        "account_policy": bundle["context"]["policy"],
        "strategy_implementation_hash": row["strategy_implementation_hash"],
        "input_bundle": bundle,
        "proposal": proposal,
        "calculation": rerun["decision"]["calculation"],
    }
    reference = {
        "account_policy_id": row["policy_id"],
        "account_policy_hash": row["policy_hash"],
        "strategy_implementation_hash": row["strategy_implementation_hash"],
        "input_hash": identity,
        "decision_id": row["decision_id"],
        "decision_core": document(settings.root, "strategy", core),
    }
    saved = book.save_strategy_decision(
        ACCOUNT,
        {
            "decision_id": row["decision_id"],
            "target_session": N,
            "expected_sequence": row["sequence"],
            "state": "PROPOSED",
            "decision_core": core,
            "proposal": {**proposal, "decision_ref": reference},
        },
        operation_id="s4-forged-save",
        expected_revision=revision,
    )
    assert saved["state"] == "INTEGRITY_ERROR" and "权威账户或市场事实" in saved["reason"]
    assert book.get_strategy_decision(ACCOUNT, target_session=N)["state"] == "PREPARED"
    assert not book.get_plan_header(ACCOUNT, target_session=N)


def test_publish_at_cutoff_does_not_prepare_or_freeze(env):
    settings, _, market, book, _ = env
    app = StrategyFourApplication(
        settings,
        market=market,
        ledger=book,
        clock=lambda: datetime.fromisoformat(N + "T09:00:00+08:00"),
    )
    assert app.publish(ACCOUNT, N)["state"] == "MISSED_CUTOFF"
    assert book.get_strategy_decision(ACCOUNT, target_session=N) is None
    assert book.get_plan_header(ACCOUNT, target_session=N) is None


def test_jump_above_frozen_cap_releases_reservation_and_next_day_keeps_cap(env):
    settings, repo, market, _, _ = env
    now = datetime.fromisoformat(NOW)

    def clock():
        return now

    book = LedgerService(settings, market=market, clock=clock, test_mode=True)
    app = StrategyFourApplication(settings, market=market, ledger=book, clock=clock)
    execution = ExecutionApplication(
        settings, market=market, ledger=book, clock=clock, test_mode=True
    )
    first = app.publish(ACCOUNT, N, execution=execution)
    assert first["state"] == "FROZEN", first
    add_execution_day(repo, N, opening="10.20", closing="10.20")
    stamp = N + "T19:00:00+08:00"
    for venue in ("SH", "SZ"):
        complete(repo, venue, "2026-11-22", "2026-11-22", (), stamp)
        complete(repo, venue, N, N, (), stamp)
    complete(repo, CODE, "2025-07-06", N, (), stamp)
    now = datetime.fromisoformat(N + "T21:00:00+08:00")
    result = execution.settle(ACCOUNT, first["plan_id"], operation_id="s4-jump")
    assert result["state"] == "APPLIED" and result["completion_status"] == "COMPLETE", result[
        "state"
    ]
    orders = book.orders(ACCOUNT, plan_id=first["plan_id"])["rows"]
    assert orders[0]["status"] == "NOT_FILLED" and orders[0]["reason"] == "LIMIT_NOT_MET"
    state = book.account_state(ACCOUNT, N)
    assert state["cash_fen"] == state["initial_cash_fen"] and state["reserved_cash_fen"] == 0
    assert (
        book.close_session(
            ACCOUNT,
            {"session": N},
            operation_id="s4-no-fill-close",
            expected_revision=state["account_revision"],
        )["state"]
        == "APPLIED"
    )
    next_day = "2026-11-24"
    resumed = app.publish(ACCOUNT, next_day, execution=execution)
    assert resumed["state"] == "FROZEN", resumed
    assert book.get_plan(ACCOUNT, target_session=next_day)["orders"][0]["limit_price"] == "10.10"


def test_revision_captures_resume_with_separate_contents(env, monkeypatch):
    import sqlite3
    from time import monotonic

    from china_stock_sim.ledger import backup_verification as verification

    settings, _, market, book, clock = env
    ids = ["daily-workflow-" + letter*64 for letter in "ab"]
    def versions():
        rows = [book.revision_state(a["account_id"]) for a in book.list_accounts()]
        return sorted([a["account_id"], a["account_revision"], a["report_revision"]] for a in rows)
    first = versions()
    assert book.capture_workflow_backup(ids[0], first)["state"] == "READY"
    app = StrategyFourApplication(settings, market=market, ledger=book, clock=clock)
    execution = ExecutionApplication(settings, market=market, ledger=book, clock=clock, test_mode=True)
    frozen = app.publish(ACCOUNT, N, execution=execution)
    assert frozen["state"] == "FROZEN"
    second = versions()
    assert first != second and [r for r in first if r[0] != ACCOUNT] == [r for r in second if r[0] != ACCOUNT]
    assert book.capture_workflow_backup(ids[1], first)["state"] == "STALE_ACCOUNT"
    assert book.capture_workflow_backup(ids[1], second)["state"] == "READY"
    original = verification.Progress.before
    def partial(progress, phase=None):
        original(progress, phase)
        if progress.units_this_call >= 17:
            raise verification.Paused
    monkeypatch.setattr(verification.Progress, "before", partial)
    for i, (identity, expected) in enumerate(zip(ids, (first, second), strict=True)):
        for attempt in range(60):
            result = book.finish_workflow_backup(identity, deadline=monotonic()+30)
            if result["state"] == "COMPLETE":
                break
            assert result["reason"] == "BACKUP_ARCHIVE_IN_PROGRESS"
            assert book.verify_backup(identity)["state"] != "READY"
            book = LedgerService(settings, market=market, clock=clock, test_mode=True)
        assert attempt > 0 and result["state"] == "COMPLETE", result
        assert book.verify_backup(identity)["state"] == "READY"
        other = settings.root/f"restored-{i}"
        assert book.restore_backup(identity, other)["state"].startswith("RESTORED")
        with sqlite3.connect(other/"data/state/ledger.sqlite3") as db:
            rows = [[a, json.loads(s)["account_revision"], json.loads(s)["report_revision"]]
                    for a, s in db.execute("select account_id,data from account_state order by account_id")]
            plans = [r[0] for r in db.execute("select id from plans where account_id=?", (ACCOUNT,))]
        assert rows == expected and plans == ([frozen["plan_id"]] if i else [])
    assert not book.pending_workflow_backups()


def test_s4_future_policy_checks_latest_identity_even_if_financial_revision_is_unchanged(env):
    from china_stock_sim.strategies.strategy_four_contract import definition

    _, _, _, book, _ = env
    revision = book.revision_state(ACCOUNT)["account_revision"]
    row = book.get_account_policy(ACCOUNT, N)
    expected = {"policy_id": row["policy_id"], "policy_hash": row["policy_hash"],
                "new_implementation_hash": definition()["implementation_hash"]}
    payload = {"effective_session": N, "reason": "isolated future adoption", "expected_policy": expected}
    first = book.schedule_account_policy(ACCOUNT, payload, operation_id="cas-1", expected_revision=revision)
    assert first["state"] == "APPLIED" and first["account_revision"] == revision
    unchanged = book.schedule_account_policy(ACCOUNT, {**payload, "effective_session": "2026-11-24"},
                                              operation_id="cas-2", expected_revision=revision)
    assert unchanged["state"] == "CONFLICT"
    assert book.get_account_policy(ACCOUNT, "2026-11-24")["policy_id"] == first["policy_id"]


def test_interrupted_archive_copy_resumes_without_publishing_an_incomplete_manifest(env, monkeypatch):
    from time import monotonic

    from china_stock_sim.ledger import maintenance
    from china_stock_sim.ledger.backup_links import require_sealed_workflow_captures

    settings, _, market, book, clock = env
    identity = "daily-workflow-" + "f"*64
    states = [book.revision_state(a["account_id"]) for a in book.list_accounts()]
    versions = sorted([s["account_id"], s["account_revision"], s["report_revision"]] for s in states)
    assert book.capture_workflow_backup(identity, versions)["state"] == "READY"
    with pytest.raises(ValueError, match="归档待完成"):
        require_sealed_workflow_captures(settings.root)
    copy_member = maintenance._copy_evidence
    def interrupt(*args, **kwargs):
        copy_member(*args, **kwargs)
        raise KeyboardInterrupt
    with monkeypatch.context() as patch:
        patch.setattr(maintenance, "_copy_evidence", interrupt)
        with pytest.raises(KeyboardInterrupt):
            book.finish_workflow_backup(identity, deadline=monotonic()+60)
    assert not (settings.root/"data/backups/ledger"/identity/"manifest.json").exists()
    restarted = LedgerService(settings, market=market, clock=clock, test_mode=True)
    assert restarted.finish_workflow_backup(identity, deadline=monotonic()+60)["state"] == "COMPLETE"
    assert restarted.verify_backup(identity)["state"] == "READY"
    require_sealed_workflow_captures(settings.root)
