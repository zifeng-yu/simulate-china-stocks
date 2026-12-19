"""Independent Strategy Four decision acceptance with fixed, source-shaped inputs."""

from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from china_stock_sim.strategies.base import PlanningContext
from china_stock_sim.strategies.strategy_four import InformationDrivenStrategy, plan

DAY = "2026-11-20"
CURRENT = "2026-11-22T20:00:00+08:00"
TARGET = "2026-11-23"
FIRST = date(2026, 10, 12)
SESSIONS = tuple((FIRST+timedelta(days=i)).isoformat() for i in range(40)
                 if (FIRST+timedelta(days=i)).weekday() < 5)
CODES = [f"SH{600001+i}" for i in range(8)]
FEES = {"version": "test", "commission_rate": "0.0003", "commission_minimum_fen": 500,
        "commission_includes_exchange_fees": True, "sell_stamp_rate": "0.0005",
        "sell_stamp_effective_from": "2023-08-28", "transfer_rate_both_sides": "0.00001",
        "transfer_effective_from": "2022-04-29", "rounding": "ROUND_HALF_UP"}


def field(value, *, previous=None, basis="YEAR_TO_DATE"):
    bounds = (value, value) if not isinstance(value, tuple) else value
    result = {"lower": str(bounds[0]), "upper": str(bounds[1]), "unit": "CNY", "basis": basis,
              "precision": "POINT" if bounds[0] == bounds[1] else "RANGE"}
    if previous is not None:
        result["previous_year"] = str(previous)
    return result


def fact(code, identity, day, *, category="REPORT", period="2026-09-30", net=120, recurring=35,
         previous=None, scope="CONSOLIDATED", accounting="ORIGINAL", publish_hour="00:00:00",
         available_at=None, extras=None, fields=None, alias=None):
    ref = f"{code}-{identity}"
    when = available_at or day+"T18:00:00+08:00"
    evidence = {
        "code": code, "date": day, "category": category, "observation_id": ref,
        "document_id": ref, "published_at": day+"T"+publish_hour+"+08:00",
        "publication_precision": "DATE" if publish_hour == "00:00:00" else "SOURCE_TIMESTAMP",
        "available_at": when, "possible_same_announcement": alias,
        "document": {"catalog_observation_id": ref, "available_at": when, "period_end": period,
                     "pdf": {"_evidence_ref": {"sha256": "f" * 64}},
                     "financial_context": {"scope": scope},
                     "fields": {"net_profit": field(net), "recurring_profit": field(recurring, previous=previous),
                                **(fields or {})}},
    }
    check = {"available_at": when, "scope": scope, "accounting_basis": accounting,
             "operating_support": "SUPPORTED", "cash_flow_applicable": True,
             "guidance_history_complete": True, "observation_ids": [ref, ref+"-pdf"], **(extras or {})}
    return evidence, check


def upgraded(code, net=120, **kw):
    return [fact(code, "latest", DAY, net=net, **kw),
            fact(code, "earlier", "2026-10-25", category="FORECAST", net=(90, 100),
                 recurring=(25, 30))]


def sustained(code, *, prev=20, other=25, extras=None, fields=None):
    return [fact(code, "latest", DAY, recurring=30, previous=prev, extras=extras,
                 fields=fields if fields is not None else {"revenue": field(130, previous=100)}),
            fact(code, "past", "2026-08-15", period="2026-06-30", recurring=other, previous=20)]


def with_facts(item, facts):
    rows = [row for row, _ in facts]
    item["disclosures"] = {"state": "READY", "data": {"notices": rows},
                           "observation_ids": [row["observation_id"] for row in rows]}
    item["source_checks"] = {row["observation_id"]: check for row, check in facts}


def security(facts=(), *, sessions=SESSIONS, close="10"):
    item = {"eligibility": "READY", "in_pool": False, "close": close,
            "adjusted_close": dict.fromkeys(sessions, "10"),
            "raw_bars": [{"date": day, "tradestatus": 1, "amount": "90000000"} for day in sessions],
            "quote": {"state": "READY", "reference_close": close, "price_floor": "5", "price_ceiling": "20"},
            "holding_review_complete": True}
    with_facts(item, facts)
    return item


def market_window(securities, *, sessions=SESSIONS, cutoff=CURRENT):
    last = date.fromisoformat(cutoff[:10])
    first = date.fromisoformat(sessions[-3])
    days = [(first+timedelta(days=i)).isoformat() for i in range((last-first).days+1)]
    result = {}
    for market in ("SH", "SZ"):
        scopes = [{"code": market, "observation_id": market+"-coverage-"+day,
                   "available_at": cutoff, "start": day, "date": day, "complete": True} for day in days]
        rows = [row for item in securities.values() for row in item["disclosures"]["data"]["notices"]
                if row["code"].startswith(market) and row["date"] in days]
        result[market] = {"state": "READY", "data": {"coverage": scopes, "notices": rows},
                          "observation_ids": [r["observation_id"] for r in scopes+rows]}
    return result


def position(code, shares, sellable=None):
    return {"code": code, "total_shares": shares, "sellable_shares": shares if sellable is None else sellable}


def thesis(code, *, entered="2026-11-09", original_category="FORECAST"):
    return {"code": code, "event_id": code+"-held", "entry_session": entered,
            "period_end": "2026-09-30", "reference_range": ["100", "150"],
            "basis": ["CONSOLIDATED", "ORIGINAL", "YEAR_TO_DATE"],
            "trigger_available_at": "2026-10-10T18:00:00+08:00", "trigger_category": original_category}


def packet(securities=None, *, held=(), cash=10_000_000, nav=10_000_000,
           pending=(), history=(), theses=None, sessions=SESSIONS, cutoff=CURRENT, target=TARGET):
    securities = securities if securities is not None else {CODES[0]: security(upgraded(CODES[0]))}
    bundle = {"schema_version": 1, "sessions": sessions, "next_session": target,
              "discovery": market_window(securities, sessions=sessions, cutoff=cutoff),
              "benchmark": {"state": "READY", "adjusted_close": dict.fromkeys(sessions, "100")},
              "pending_orders": pending, "entry_history": history,
              "holding_theses": theses or {}}
    return PlanningContext(account_id="isolated", strategy_id="S4",
        target_session=target, market_as_of=sessions[-1], input_cutoff=cutoff, generated_at=cutoff,
        account={"positions": list(held), "available_cash_fen": cash},
        policy={"parameters": {}}, net_assets_fen=nav, securities=securities, fee_policy=FEES,
        task_sessions=(target,), input_bundle={"strategy_four": bundle})


def bundle(ctx):
    return ctx.input_bundle["strategy_four"]


def intent(ctx, side=None):
    return [v for v in plan(ctx).ordered_intents if not side or v["side"] == side]


def exclusion(ctx, code):
    return {row["kind"] for row in plan(ctx).calculation["exclusions"] if row["code"] == code}


def test_verified_upgrade_outside_monthly_pool_is_pure_and_fee_bounded():
    ctx = packet()
    original = deepcopy(ctx)
    result = InformationDrivenStrategy().plan(ctx)
    assert ctx == original and result == plan(ctx)
    first = result.ordered_intents[0]
    assert first["side"] == "BUY" and first["reason"] == "EARNINGS_UPGRADE"
    assert first["limit_price"] == "10.10" and first["quantity"] == 900
    assert result.calculation["sizing"][0]["committed_cash_fen"] < 1_000_000
    assert set(first) == {"code", "side", "reason", "order_index", "quantity", "limit_price"}
    record = result.calculation["proposed_event_changes"][0]
    assert record["kind"] == "OPEN_ENTRY" and record["first_buy_limit"] == "10.10"
    assert record["trigger_observation_id"] == CODES[0]+"-latest"
    assert len(record["evidence"]) == 4


@pytest.mark.parametrize("net,why", [(99,"WITHIN_PRIOR_GUIDANCE"), (100,"WITHIN_PRIOR_GUIDANCE"),
    ((100,130),"UPGRADE_NOT_STRICT"), (85,"UPGRADE_NOT_STRICT")])
def test_within_old_range_or_touching_bound_does_not_reenter(net, why):
    code = CODES[0]
    ctx = packet({code: security(upgraded(code, net=net))})
    assert not intent(ctx) and why in exclusion(ctx, code)


@pytest.mark.parametrize("change,reason", [
    ({"scope":"PARENT_ONLY"}, "GUIDANCE_NOT_COMPARABLE"),
    ({"accounting":"REVISED"}, "GUIDANCE_NOT_COMPARABLE"),
    ({"recurring":24}, "UPGRADE_OPERATING_SUPPORT_UNCONFIRMED"),
    ({"extras":{"operating_support":"ONE_OFF"}}, "UPGRADE_OPERATING_SUPPORT_UNCONFIRMED"),
    ({"available_at":"2026-11-22T22:00:00+08:00"}, None),
])
def test_new_upgrade_defers_uncertain_financials_and_respects_usable_time(change, reason):
    code = CODES[0]
    ctx = packet({code: security(upgraded(code, **change))})
    assert not intent(ctx)
    if reason:
        assert reason in exclusion(ctx, code) and plan(ctx).state == "READY"
        issue = plan(ctx).calculation["exclusions"][0]
        assert issue["disposition"] == "NEW_CANDIDATE_REVIEW_PENDING" and issue["evidence"]
        other = CODES[1]
        mixed = packet({code: security(upgraded(code, **change)), other: security(upgraded(other))})
        assert [order["code"] for order in intent(mixed, "BUY")] == [other]


def test_date_only_same_day_old_guidance_needs_verified_order():
    code = CODES[0]
    old = fact(code, "old", DAY, category="FORECAST", net=(90, 100), recurring=25)
    new = fact(code, "znew", DAY)
    ctx = packet({code: security([old,new])})
    assert not intent(ctx)
    new[1]["related_observation_ids"] = [old[0]["observation_id"]]
    assert intent(ctx)[0]["reason"] == "EARNINGS_UPGRADE"


def test_sustained_improvement_and_exact_prior_year_fallback():
    code = CODES[0]
    facts = sustained(code, prev=None)
    facts.append(fact(code,"prev-q3","2025-10-25",period="2025-09-30",recurring=20))
    ctx = packet({code: security(facts)})
    result = plan(ctx)
    assert result.ordered_intents[0]["reason"] == "SUSTAINED_IMPROVEMENT"
    assert code+"-prev-q3-pdf" in result.targets[0]["evidence"]
    no_prior = packet({code: security(facts[:-1])})
    assert not intent(no_prior) and "TWO_REPORT_COMPARISONS_UNAVAILABLE" in exclusion(no_prior,code)


@pytest.mark.parametrize("change,why", [
    ({"prev":-4},"TWO_POSITIVE_COMPARABLE_IMPROVEMENTS_REQUIRED"),
    ({"other":20},"TWO_POSITIVE_COMPARABLE_IMPROVEMENTS_REQUIRED"),
    ({"extras":{"guidance_history_complete":False}},"GUIDANCE_HISTORY_UNCONFIRMED"),
    ({"fields":{"operating_cash":field(20,previous=15)},
      "extras":{"cash_flow_applicable":False}},"SUSTAINED_OPERATING_SUPPORT_REQUIRED"),
])
def test_sustained_accounts_for_positive_bases_and_operating_support(change, why):
    code = CODES[0]
    ctx = packet({code: security(sustained(code, **change))})
    assert not intent(ctx) and why in exclusion(ctx, code)


def test_rank_groups_growth_cap_and_five_day_ties():
    symbols = [CODES[0], CODES[1], CODES[2], CODES[3]]
    ctx = packet({
        symbols[3]:security(upgraded(symbols[3], net=300)),
        symbols[1]:security(sustained(symbols[1],prev=1)),
        symbols[2]:security(upgraded(symbols[2], net=220)),
        symbols[0]:security(upgraded(symbols[0], net=225)),
    })
    ctx.securities[symbols[3]]["adjusted_close"][DAY] = "9"
    results = plan(ctx).calculation["ranking"]
    assert [x["code"] for x in results] == [symbols[3], symbols[0], symbols[2], symbols[1]]
    assert Decimal(results[0]["improvement"]) == 2
    assert Decimal(results[0]["rank_improvement"]) == 1


def test_equivalent_cross_source_notice_is_used_once_and_disagreement_waits():
    code = CODES[0]
    rows = upgraded(code, alias="same-publication")
    shadow = fact(code, "shadow", DAY, alias="same-publication")
    ctx = packet({code: security([shadow, *rows])})
    result = plan(ctx)
    assert len(result.ordered_intents) == len(result.calculation["ranking"]) == 1
    shadow[0]["document"]["fields"]["net_profit"] = field(121)
    assert exclusion(ctx, code) == {"DISCLOSURE_INPUT_PENDING"}
    assert not intent(ctx)


def test_reserved_buy_keeps_slot_and_defensive_exposure_budget():
    stocks = CODES[:7]
    ctx = packet({code: security(upgraded(code)) for code in reversed(stocks)})
    baseline = plan(ctx)
    assert [r["code"] for r in baseline.ordered_intents] == stocks[:5]
    bundle(ctx)["pending_orders"] = [{
        "code": CODES[-1], "side": "BUY", "order_id": "preexisting",
        "remaining_shares": 100, "reserved_fen": 2_750_000,
    }]
    bundle(ctx)["benchmark"]["state"] = "PARTIAL"
    assert len(intent(ctx)) == 1
    audit = plan(ctx).calculation
    assert audit["portfolio_with_commitments_fen"] <= 3_000_000
    assert audit["reserved_fen"] == 2_750_000


def test_market_price_response_median_and_benchmark_defensive_limits():
    code = CODES[0]
    ctx = packet({code:security(upgraded(code,net=110))})
    ctx.securities[code]["adjusted_close"][DAY] = "11"
    assert exclusion(ctx,code) == {"EVENT_PRICE_ALREADY_REACTED"}
    ctx.securities[code]["adjusted_close"][DAY] = "10"
    bundle(ctx)["benchmark"]["adjusted_close"][DAY] = "90"
    ctx.securities[code]["source_checks"][code+"-latest"]["event_reference_session"] = "2026-11-19"
    # A milder decline preserves the entry while activating the defensive cap.
    bundle(ctx)["benchmark"]["adjusted_close"][DAY] = "99"
    assert plan(ctx).calculation["market_regime"] == "BENCHMARK_DEFENSIVE"
    assert intent(ctx)[0]["quantity"] == 400
    bundle(ctx)["benchmark"]["state"] = "PARTIAL"
    assert plan(ctx).calculation["market_regime"] == "BENCHMARK_UNAVAILABLE"
    assert intent(ctx)[0]["quantity"] == 400
    for bar in ctx.securities[code]["raw_bars"][-20:]:
        bar["amount"] = "49000000"
    assert exclusion(ctx,code) == {"LOW_TURNOVER"}
    ctx.securities[code]["raw_bars"] = []
    assert exclusion(ctx,code) == {"PRICE_OR_TURNOVER_PENDING"}


def test_whole_market_discovery_gap_allows_only_confirmed_exit():
    stock, acquire = CODES[:2]
    t = thesis(stock)
    risk = fact(stock, "risk", DAY, category="RISK", extras={"holding_effect":"MAJOR_RISK"})
    ctx = packet({stock:security([risk]), acquire:security(upgraded(acquire))},
                 held=[position(stock,150)], theses={stock:t})
    bundle(ctx)["discovery"]["SZ"]["data"]["coverage"].pop()
    result = plan(ctx)
    assert result.calculation["discovery_complete"] is False
    assert [(v["code"],v["limit_price"],v["quantity"]) for v in result.ordered_intents] == [
        (stock,"9.70",150)]
    assert result.calculation["holding_decisions"][0]["reason"] == "MAJOR_RISK"


def test_unconfirmed_risk_does_not_liquidate_and_unproven_holdings_wait():
    stock = CODES[0]
    risk = fact(stock,"risk",DAY,category="RISK",extras={"holding_effect":"MAJOR_RISK"})
    risk[1]["available_at"] = "2026-11-23T07:30:00+08:00"
    ctx = packet({stock:security([risk])},held=[position(stock,150)],theses={stock:thesis(stock)})
    assert not intent(ctx)
    ctx.securities[stock]["holding_review_complete"] = False
    assert plan(ctx).state=="WAITING_INPUT"


def test_confirmed_major_risk_blocks_new_entry_and_exits_without_old_thesis():
    code = CODES[0]
    risk = fact(code, "risk", "2026-11-21", category="RISK", extras={"holding_effect": "MAJOR_RISK"})
    market = {code: security([risk, *upgraded(code)])}
    candidate = packet(market)
    assert not intent(candidate) and exclusion(candidate, code) == {"CONFIRMED_MATERIAL_RISK"}
    held = packet(market, held=[position(code, 150)])
    assert intent(held)[0]["reason"] == "MAJOR_RISK"


@pytest.mark.parametrize("entered,review,reason", [
    (SESSIONS[-11],True,"THESIS_UNCHANGED"),
    (SESSIONS[-21],True,"CATALYST_EXPIRED"),
    (SESSIONS[-20],True,"THESIS_UNCHANGED"),
    (SESSIONS[-5],False,"THESIS_UNCHANGED"),
])
def test_fixed_review_clock_uses_completed_sessions(entered, review, reason):
    code = CODES[0]
    ctx = packet({code:security()},held=[position(code,300)],theses={code:thesis(code,entered=entered)})
    h = plan(ctx).calculation["holding_decisions"][0]
    assert h["review_due"] is review and h["reason"]==reason
    assert bool(intent(ctx)) == (reason=="CATALYST_EXPIRED")


def test_fixed_trim_target_stays_on_recovery_and_risk_can_override_it():
    code = CODES[0]
    t = thesis(code, original_category="REPORT")
    weakened = fact(code,"weak",DAY,category="REPORT",
                    extras={"holding_effect":"WEAKENED","related_event_ids":[t["event_id"]]})
    ctx = packet({code:security([weakened])},held=[position(code,750)],theses={code:t})
    first = plan(ctx)
    assert first.ordered_intents[0]["quantity"] == 250
    trim = first.calculation["proposed_event_changes"][0]
    assert trim["target_shares"] == 500
    t["exit_target"] = trim
    ctx.account["positions"] = [position(code,650)]
    ctx = replace(ctx, net_assets_fen=20_000_000)
    assert intent(ctx)[0]["quantity"] == 150
    assert not plan(ctx).calculation["proposed_event_changes"]
    risk = fact(code,"major","2026-11-21",category="RISK",extras={"holding_effect":"MAJOR_RISK"})
    with_facts(ctx.securities[code],[weakened,risk])
    assert intent(ctx)[0]["quantity"] == 650
    assert plan(ctx).calculation["proposed_event_changes"][0]["target_shares"] == 0


def test_later_report_can_refute_a_sustained_holding_with_comparable_values():
    code = CODES[0]
    t = {**thesis(code, original_category="REPORT"), "mode": "SUSTAINED_IMPROVEMENT",
         "period_end": "2026-06-30"}
    market = {code: security([fact(code, "miss", DAY, recurring=15, previous=20)])}
    ctx = packet(market, held=[position(code, 750)], theses={code:t})
    assert intent(ctx)[0]["reason"] == "OPERATING_MISS"
    with_facts(market[code], [fact(code, "flat", DAY, recurring=20, previous=20)])
    assert intent(ctx)[0]["reason"] == "WEAKENED"
    assert plan(ctx).calculation["proposed_event_changes"][0]["target_shares"] == 500


def test_supported_followup_can_keep_holding_after_expiry_and_fulfilment_can_exit():
    code = CODES[0]
    t = {**thesis(code, entered=SESSIONS[-21]), "recurring_floor": "30",
         "recurring_basis": ["CONSOLIDATED", "ORIGINAL", "YEAR_TO_DATE"]}
    market = {code: security([fact(code, "stronger", DAY, net=155, recurring=40)])}
    ctx = packet(market, held=[position(code, 750)], theses={code:t})
    assert not intent(ctx)
    assert plan(ctx).calculation["holding_decisions"][0]["reason"] == "NEW_SUPPORT_CONFIRMED"
    with_facts(market[code], [fact(code, "fulfilled", DAY, net=135, recurring=25)])
    assert intent(ctx)[0]["reason"] == "FULFILLED"


def test_execution_shape_reuses_normalizer_without_publishing():
    from china_stock_sim.common.plan_validation import normalize_proposal

    ctx = packet()
    result = plan(ctx)
    proposal = normalize_proposal({
        "target_session": ctx.target_session, "market_as_of": ctx.market_as_of,
        "input_cutoff": ctx.input_cutoff, "generated_at": ctx.generated_at,
        "ordered_intents": result.ordered_intents,
    })
    assert proposal["ordered_intents"][0]["quantity"] == 900
    assert "sizing" not in proposal["ordered_intents"][0]


def test_buy_reservations_and_tplus1_do_not_reuse_cash_or_slots():
    hold, buy, old_pending = CODES[:3]
    risk = fact(hold,"risk",DAY,category="RISK",extras={"holding_effect":"MAJOR_RISK"})
    ctx = packet({hold:security([risk]), buy:security(upgraded(buy))},
                 held=[position(hold,300,150)],cash=1_000,
                 pending=[{"side":"SELL","code":hold,"order_id":"same-side",
                           "remaining_shares":100,"reserved_fen":0},
                          {"side":"BUY","code":old_pending,"order_id":"reserved",
                           "remaining_shares":100,"reserved_fen":100_000}],
                 theses={hold:thesis(hold)})
    result = plan(ctx)
    assert not intent(ctx,"BUY")
    assert result.ordered_intents[0]["quantity"] == 50
    assert result.calculation["buy_committed_fen"] == 0


def test_expired_idempotency_limits_and_material_new_event():
    code = CODES[0]
    first = packet()
    consent = plan(first).calculation["proposed_event_changes"][0]
    again = packet({code:security(upgraded(code),close="12")},history=[consent])
    assert intent(again)[0]["limit_price"] == "10.10"
    assert not plan(again).calculation["proposed_event_changes"]
    again.securities[code]["close"] = "9"
    again.securities[code]["quote"]["reference_close"] = "9"
    assert intent(again)[0]["limit_price"] == "9.09"
    failed_day = {**consent,"publication_date":"2026-11-15"}
    expired = packet(history=[failed_day])
    assert not intent(expired)
    assert plan(expired).calculation["proposed_event_changes"][0]["reason"]=="DISCOVERY_WINDOW_EXPIRED"
    same_period = {**consent,"status":"FILLED"}
    assert not intent(packet(history=[same_period]))
    successor = fact(code,"new","2026-11-21",net=150,
        extras={"related_event_ids":[consent["event_id"]],"new_event_after":[consent["event_id"]]})
    news = {code:security([successor,*upgraded(code)])}
    close = packet(news,history=[consent])
    assert not intent(close)
    assert plan(close).calculation["proposed_event_changes"][0]["reason"]=="MATERIAL_EVENT_CHANGE"
    next_event = plan(packet(news,history=[{**consent,"status":"ENDED"}]))
    assert next_event.calculation["proposed_event_changes"][0]["event_id"] != consent["event_id"]


def test_frozen_x_plus_one_and_late_reversal_moves_to_x_plus_two():
    code = CODES[0]
    first = packet()
    proposal = plan(first)
    bundle(first)["frozen"] = True
    assert plan(first).no_order_reason == "TARGET_ALREADY_FROZEN"
    second_sessions = (*SESSIONS,TARGET)
    old = proposal.calculation["proposed_event_changes"][0]
    reversal = fact(code,"withdraw","2026-11-23",category="WITHDRAWAL",
                    extras={"holding_effect":"WITHDRAWN","related_event_ids":[old["event_id"]]})
    ctx = packet({code:security([reversal],sessions=second_sessions)},held=[position(code,900,200)],
                 sessions=second_sessions, target="2026-11-24",cutoff="2026-11-23T23:00:00+08:00",
                 theses={code:{**old,"entry_session":"2026-11-23"}})
    assert intent(ctx)[0]["reason"] == "WITHDRAWN"
    assert intent(ctx)[0]["quantity"] == 200


def test_clock_and_no_order_states():
    empty = packet({})
    assert plan(empty).state == "READY" and plan(empty).no_order_reason == "NO_ACTIONABLE_TARGETS"
    assert plan(replace(empty, generated_at=TARGET+"T09:00:00+08:00")).no_order_reason=="MISSED_CUTOFF"
    assert plan(replace(empty, input_cutoff=DAY+"T17:59:59+08:00")).no_order_reason=="MARKET_DAY_NOT_COMPLETE"
    bundle(empty)["next_session"] = "2026-11-24"
    assert plan(empty).no_order_reason=="TRADING_CALENDAR_UNAVAILABLE"


def test_linked_restating_announcements_require_every_original_and_allow_independent_upgrade():
    from china_stock_sim.market.disclosure_text import extract
    from china_stock_sim.strategies.strategy_four_facts import entry_signal, notices

    code = CODES[0]
    pair = []
    for idx, title in enumerate(("更正公告", "追溯附注")):
        row, check = fact(code, title, DAY, category="CORRECTION", period=None)
        row.update(title=title, source="cninfo", document_id="cn:" + str(idx+1),
                   explicit_related=[str(2-idx)])
        text = "本次更正仅涉及2022至2025年度。本次更正不影响本期经营业绩。详见《" + ("追溯附注" if idx == 0 else "更正公告") + "》。"
        row["document"].update(extract([text], title, "CORRECTION"))
        pair.append((row, check))
    ctx = packet({code: security(pair)})
    decision = plan(ctx)
    assert decision.state == "READY" and not decision.ordered_intents
    evidence = decision.calculation["exclusions"][0]
    assert evidence["kind"] == "HISTORICAL_RESTATEMENT_ONLY" and len(evidence["evidence"]) == 4
    assert intent(packet({code: security([*pair, *upgraded(code)])}), "BUY")
    records, _, ids = notices(security(pair), code, datetime.fromisoformat(CURRENT))
    assert entry_signal(records, ids, DAY, DAY, protected=True) == (None, "FINANCIAL_DOCUMENT_UNAVAILABLE")
    pair[0][0]["document"] = None
    assert plan(packet({code: security(pair)})).state == "WAITING_INPUT"


@pytest.mark.parametrize("text", ["追溯调整2022至2025年度。", "本次更正仅涉及2025年度。可能不影响本期经营业绩。",
                                  "本次更正仅涉及2025年度。本次更正对本期财务报表。"])
def test_stated_years_alone_cannot_qualify_a_correction(text):
    from china_stock_sim.market.disclosure_text import extract
    assert "historical_only" not in extract([text], "历史会计差错更正", "CORRECTION")["financial_context"]


def test_many_deferred_issuers_preserve_valid_buy_and_open_event_guard():
    codes = [f"SH600{i:03d}" for i in range(101)]
    rows = {code: security(upgraded(code, scope="PARENT_ONLY")) for code in codes}
    rows[codes[-1]] = security(upgraded(codes[-1]))
    decision = plan(packet(rows))
    assert [order["code"] for order in decision.ordered_intents] == [codes[-1]]
    assert len(decision.calculation["exclusions"]) == 100
    opened = {"code": codes[0], "period_end": "2026-09-30", "status": "OPEN",
              "event_id": "open", "publication_date": DAY, "trigger_available_at": CURRENT}
    decision = plan(packet({codes[0]: rows[codes[0]]}, history=(opened,)))
    assert decision.state == "WAITING_INPUT" and not decision.ordered_intents


def test_different_pdf_for_same_correction_is_not_an_alias():
    code = CODES[0]
    pair = [fact(code, key, DAY, category="CORRECTION", alias="same") for key in ("a", "b")]
    pair[1][0]["document"]["pdf"]["_evidence_ref"]["sha256"] = "e"*64
    ctx = packet({code: security(pair)})
    assert exclusion(ctx, code) == {"DISCLOSURE_INPUT_PENDING"}
    assert plan(ctx).state == "WAITING_INPUT"
