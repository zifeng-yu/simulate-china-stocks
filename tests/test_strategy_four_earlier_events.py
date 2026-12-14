"""Prior local market directories may expose a verified fourth/fifth-day signal, after current candidates."""

import pytest
from test_strategy_four_application import ACCOUNT, CODE, D, N, app, env, execution

assert app and env and execution


@pytest.mark.parametrize(
    "env,eligible,reason",
    [
        ({"report_day": "2026-11-17"}, True, None),
        ({"report_day": "2026-11-17", "earlier_complete": False}, False, None),
        ({"report_day": "2026-11-17", "report_net": 95}, False, "WITHIN_PRIOR_GUIDANCE"),
    ],
    indirect=["env"],
)
def test_fifth_day_only_accepts_complete_positive_issuer_after_current_scope(
    env, app, execution, eligible, reason
):
    _, _, _, book, _ = env
    before = app.preview(ACCOUNT, N, include_input=True)
    assert before["state"] == "PREVIEW_READY" and not before["proposal_preview"]["ordered_intents"]
    old = book.get_account_policy(ACCOUNT, N)
    receipt = book.schedule_account_policy(
        ACCOUNT,
        {
            "effective_session": N,
            "reason": "隔离扩大后备公告范围",
            "strategy_parameters": {"discovery_sessions": 5},
        },
        operation_id="isolated-five",
        expected_revision=book.revision_state(ACCOUNT)["account_revision"],
    )
    assert receipt["state"] == "APPLIED", receipt
    result = app.preview(ACCOUNT, N, include_input=True)
    assert result["state"] == "PREVIEW_READY", result
    original = result["input_bundle"]
    assert bool(result["proposal_preview"]["ordered_intents"]) is eligible
    freeze = app.publish(ACCOUNT, N, execution=execution)
    assert freeze["state"] == "FROZEN", freeze
    plan = book.get_plan(ACCOUNT, target_session=N)
    assert bool(plan["orders"]) is eligible
    assert book.get_account_policy(ACCOUNT, N)["policy_id"] != old["policy_id"]
    if eligible:
        assert len(plan["orders"]) == 1 and plan["orders"][0]["code"] == CODE
        assert result["proposal_preview"]["ordered_intents"][0]["reason"] == "EARNINGS_UPGRADE"
        assert original["strategy_four"]["selected_new_issuers"] == [CODE]
        assert app.publish(ACCOUNT, N, execution=execution)["state"] == "FROZEN"
        assert book.get_plan(ACCOUNT, target_session=N)["orders"] == plan["orders"]
        from china_stock_sim.config import load_settings
        from china_stock_sim.ledger import LedgerService

        archive = book.backup(label="manual")
        assert archive["state"] == "COMPLETE", archive
        assert book.verify_backup(archive["backup_id"])["state"] == "READY"
        copied_root = book.root / "isolated-restored-issuer"
        restored = book.restore_backup(archive["backup_id"], copied_root)
        assert restored["state"] == "RESTORED_AUDIT_PARTIAL", restored
        recovered = LedgerService(load_settings(copied_root))
        assert recovered.get_plan(ACCOUNT, target_session=N)["orders"] == plan["orders"]
        assert (
            recovered.get_account_policy(ACCOUNT, N)["policy"]["parameters"]["discovery_sessions"]
            == 5
        )
    else:
        assert plan["no_order_reason"] == "NO_ACTIONABLE_TARGETS"
        if reason:
            from china_stock_sim.ledger.decision_evidence import read_business_document

            dec = book.get_strategy_decision(ACCOUNT, target_session=N)
            core = read_business_document(book.root, dec["decision_core"])[0]
            assert reason in {
                r["kind"] for r in core["calculation"]["earlier_discovery"]["exclusions"]
            }


@pytest.mark.parametrize("env", [{"report_day": "2026-11-17"}], indirect=True)
def test_earlier_signal_never_rebuys_ended_filled_or_open_event_and_rejects_price_chase(env, app):
    from copy import deepcopy

    from china_stock_sim.strategies.base import PlanningContext
    from china_stock_sim.strategies.strategy_four import plan

    _, _, _, book, _ = env
    receipt = book.schedule_account_policy(
        ACCOUNT,
        {
            "effective_session": N,
            "reason": "隔离时点核对",
            "strategy_parameters": {"discovery_sessions": 5},
        },
        operation_id="isolated-fifth-event-guard",
        expected_revision=book.revision_state(ACCOUNT)["account_revision"],
    )
    assert receipt["state"] == "APPLIED"
    output = app.preview(ACCOUNT, N, include_input=True)
    bundle = output["input_bundle"]

    def calculate(record):
        return plan(
            PlanningContext(
                **{**record["context"], "task_sessions": tuple(record["context"]["task_sessions"])},
                input_bundle=record,
            )
        )

    first = calculate(bundle)
    assert len(first.ordered_intents) == 1
    event = next(
        c for c in first.calculation["proposed_event_changes"] if c["kind"] == "OPEN_ENTRY"
    )
    for status in ("ENDED", "FILLED", "OPEN"):
        blocked = deepcopy(bundle)
        blocked["strategy_four"]["entry_history"] = [{**event, "status": status}]
        result = calculate(blocked)
        assert not result.ordered_intents
    for missing in (True, False):
        blocked = deepcopy(bundle)
        if missing:
            blocked["strategy_four"]["benchmark"] = {"state": "WAITING_DATA", "adjusted_close": {}}
        else:
            blocked["context"]["securities"][CODE]["adjusted_close"][D] = "10.05"
        result = calculate(blocked)
        assert not result.ordered_intents
        assert "EARLIER_EVENT_PRICE_UNCONFIRMED_OR_HIGHER" in {
            v["kind"] for v in result.calculation["earlier_discovery"]["exclusions"]
        }


@pytest.mark.parametrize("env", [{"report_day": "2026-11-17", "prior_session_only": True}], indirect=True)
def test_normal_collector_can_fund_independent_issuer_then_freeze(env, app, execution, monkeypatch):
    """Only transport is synthetic. Use public collection, actual normalized facts, planning and ledger."""
    import time
    from types import SimpleNamespace

    import test_market_update

    from china_stock_sim.application.workflow_strategy_four import _collect
    from china_stock_sim.market import update as market_update
    from china_stock_sim.market.disclosure_collect import DisclosureCollector

    settings, repo, market, book, clock = env
    calls = []

    class LocalSource(test_market_update.FakeSource):
        def fetch(self, query, params):
            if query in {"dividends", "events"}:
                self.calls.append((self.provider_id, query, dict(params)))
                return {"provider": self.provider_id, "adapter_version": self.adapter_version,
                        "fetched_at": self.clock().isoformat(),
                        "fields": ["code","dividOperateDate","dividCashPsBeforeTax"], "rows": []}
            result = super().fetch(query, params)
            if query == "history":
                for row in result["rows"]:
                    row.update(amount="90000000", volume="9000000", preclose="10.00")
            return result

    providers = {name: LocalSource(name, clock, calls) for name in ("baostock", "eastmoney", "tencent")}
    monkeypatch.setattr(market_update, "provider_registry", lambda timeout: providers)
    monkeypatch.setattr(test_market_update, "STOCKS", (CODE,))
    import json

    from test_disclosure_data import body, row
    disclosure_calls=[]
    def disclosure_transport(kind, params, timeout, *, max_bytes=None):
        assert kind == "cninfo" and params["stock"].startswith(CODE[2:]+","), (kind,params)
        disclosure_calls.append((kind,params))
        rows=[row("2026-11-17", 12, sse=True, title="公司2026年前三季度报告"),
              row("2026-10-22", 11, sse=True, title="公司2026年前三季度业绩预告")]
        return json.dumps(body(rows,len(rows))).encode(),clock().isoformat(),"https://www.cninfo.com.cn/"
    collector = DisclosureCollector(settings.root, clock=clock, transport=disclosure_transport,
                                    sleeper=lambda seconds: None)
    monkeypatch.setattr("china_stock_sim.application.workflow_strategy_four.DisclosureCollector", lambda *a, **k: collector)
    workflow = SimpleNamespace(ledger=book, market=market, root=settings.root, clock=clock, _now=clock,
                               deadline=time.monotonic()+240)
    cutoff = clock().isoformat()
    first_day = market.calendar_operation("window", D, size=20, knowledge_cutoff=cutoff).data[0]
    assert not market.security(CODE,knowledge_cutoff=cutoff).ready
    assert not market.disclosures(code=CODE,start="2025-07-06",end="2026-11-22",knowledge_cutoff=cutoff).ready
    assert not market.pool(N, knowledge_cutoff=cutoff).ready
    assert not market.prices(CODE, first_day, D, knowledge_cutoff=cutoff).ready
    assert not market.event_coverage(CODE, first_day, D, knowledge_cutoff=cutoff).ready
    initial = _collect(workflow, ACCOUNT, D, N, 210)
    assert initial["collection_state"] == "COMPLETE" and not calls, initial
    registered = book.schedule_account_policy(ACCOUNT, {"effective_session":N,
        "reason":"隔离核验独立候选采集", "strategy_parameters":{"discovery_sessions":5}},
        operation_id="independent-issuer-supply",expected_revision=book.revision_state(ACCOUNT)["account_revision"])
    assert registered["state"] == "APPLIED"
    assert not app.preview(ACCOUNT,N)["proposal_preview"]["ordered_intents"]
    result = _collect(workflow, ACCOUNT, D, N, 210)
    supplemental = result["earlier_collection"]
    assert result["collection_state"]=="COMPLETE" and supplemental["codes"] == [CODE], result
    assert {q for _,q,p in calls if p.get("code")==CODE} >= {"history","dividends","events"}, (calls, result)
    assert supplemental["requests"] == len(calls) and supplemental["market"]["state"] == "COMPLETE", result
    assert market.security(CODE,knowledge_cutoff=cutoff).ready
    assert market.prices(CODE,first_day,D,knowledge_cutoff=cutoff).ready
    assert market.event_coverage(CODE,first_day,D,knowledge_cutoff=cutoff).ready
    assert not market.pool(N,knowledge_cutoff=cutoff).ready
    assert len(disclosure_calls) >= 2
    assert market.disclosures(code=CODE,start="2025-07-06",end="2026-11-22",knowledge_cutoff=cutoff).ready
    after = _collect(workflow, ACCOUNT, D, N, 210)
    assert after["collection_state"] == "UNCHANGED" and not after["requests_this_run"]
    frozen=app.publish(ACCOUNT,N,execution=execution)
    assert frozen["state"]=="FROZEN",frozen
    plan=book.get_plan(ACCOUNT,target_session=N)
    assert len(plan["orders"])==1 and plan["orders"][0]["code"]==CODE, plan


@pytest.mark.parametrize("env", [{"report_day": "2026-11-17", "prior_session_only": True}], indirect=True)
def test_optional_market_failure_leaves_primary_and_disposition_available(env, app, execution, monkeypatch):
    from china_stock_sim.market.disclosure_collect import DisclosureCollector
    from china_stock_sim.market.service import MarketDataService

    settings, _, _, book, clock=env
    policy=book.schedule_account_policy(ACCOUNT, {"effective_session":N,
        "reason":"隔离核对外部失败", "strategy_parameters":{"discovery_sessions":5}},
        operation_id="independent-no-proof",expected_revision=book.revision_state(ACCOUNT)["account_revision"])
    assert policy["state"]=="APPLIED"
    def unavailable(*a, **k):
        raise OSError("isolated")
    monkeypatch.setattr(MarketDataService,"update",unavailable)
    collector=DisclosureCollector(settings.root,clock=clock,transport=unavailable,sleeper=lambda _:None)
    result=collector.run(as_of=D,target=N,download=True,download_market=True,discovery_sessions=5,budget_seconds=210)
    assert result["state"]=="COMPLETE" and result["earlier_collection"]["state"]=="PARTIAL",result
    assert result["directories_complete"]==result["directories_required"]
    assert {i["kind"] for i in result["earlier_collection"]["issues"]} >= {"EARLIER_MARKET_PENDING","COVERAGE_GAP"}
    assert not result["issues"] and not result["deep_read_codes"]
    assert app.publish(ACCOUNT,N,execution=execution)["state"]=="FROZEN"
    assert book.get_plan(ACCOUNT,target_session=N)["no_order_reason"]=="NO_ACTIONABLE_TARGETS"


@pytest.mark.parametrize("env", [{"report_day": "2026-11-17", "prior_session_only": True}], indirect=True)
def test_no_optional_dispatch_until_primary_directory_is_sealed(env, monkeypatch):
    from china_stock_sim.market.disclosure_collect import DisclosureCollector
    settings, _, _, _, clock=env
    collector=DisclosureCollector(settings.root,clock=clock,
        transport=lambda *a,**k: pytest.fail("fixture should reuse other originals"),sleeper=lambda _:None)
    actual=collector._try_window
    def missing(scope,org=None):
        if scope==("SH",D,D):
            return
        return actual(scope,org)
    monkeypatch.setattr(collector,"_try_window",missing)
    monkeypatch.setattr(collector,"_earlier_market_work",lambda *a,**k:pytest.fail("primary unfinished"))
    result=collector.run(as_of=D,target=N,download=True,download_market=True,discovery_sessions=5,budget_seconds=210)
    assert result["state"]=="PARTIAL" and {"market":"SH","date":D} in result["missing_windows"]
    assert "earlier_collection" not in result
