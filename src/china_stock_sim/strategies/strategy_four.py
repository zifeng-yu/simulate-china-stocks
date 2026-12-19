"""Pure fixed-input planner for Strategy Four. The application owns durable writes."""

from datetime import date, timedelta
from decimal import ROUND_FLOOR, Decimal, localcontext
from statistics import median
from zoneinfo import ZoneInfo

from china_stock_sim.common.fees import aware_time, integer, money, number, session_date
from china_stock_sim.common.policies import policy_digest
from china_stock_sim.common.wire import to_wire

from .base import PlanningContext, StrategyDecision
from .sizing import buy_size, limit_price, sell_size
from .strategy_four_facts import (
    MAIN_BOARD,
    decimal,
    discovery_window,
    entry_signal,
    notices,
    reference_ids,
    visible,
)

STRATEGY_ID = "S4"
SHANGHAI = ZoneInfo("Asia/Shanghai")
DEFAULTS = {
    "target_weight": "0.10", "max_holdings": 5, "portfolio_cap": "0.50",
    "defensive_target_weight": "0.05", "defensive_portfolio_cap": "0.30",
    "trim_weight": "0.05", "min_median_turnover_yuan": "50000000",
    "buy_limit_offset": "0.01", "sell_limit_offset": "0.01", "risk_sell_offset": "0.03",
    "review_sessions": 10, "expiry_sessions": 20, "ranking_growth_cap": "1.00",
}
EXIT_EFFECTS = {
    "MAJOR_RISK": {"RISK"},
    "WITHDRAWN": {"WITHDRAWAL"},
    "GUIDANCE_DOWN": {"FORECAST", "CORRECTION", "EXPRESS", "REPORT"},
    "OPERATING_MISS": {"EXPRESS", "REPORT", "CORRECTION"},
    "WEAKENED": {"FORECAST", "EXPRESS", "REPORT", "CORRECTION"},
    "FULFILLED": {"REPORT", "EXPRESS"},
    "CONTINUED": {"FORECAST", "EXPRESS", "REPORT", "CORRECTION"},
}


def _parameters(changes):
    if not isinstance(changes, dict) or set(changes) - set(DEFAULTS) - {"discovery_sessions"}:
        raise ValueError("策略四政策含未知参数")
    if "discovery_sessions" in changes and (type(changes["discovery_sessions"]) is not int
            or changes["discovery_sessions"] not in (3, 5)):
        raise ValueError("策略四发现范围仅支持3或5个交易日")
    settings = {**DEFAULTS, **changes}
    for key, default in DEFAULTS.items():
        if isinstance(default, int):
            integer(settings[key], minimum=1)
        else:
            if not isinstance(settings[key], str):
                raise ValueError("策略四比例和金额参数须为十进制字符串")
            settings[key] = number(settings[key], positive=key not in {
                "buy_limit_offset", "sell_limit_offset", "risk_sell_offset"})
    if (not 0 < settings["defensive_target_weight"] <= settings["target_weight"] <= 1
            or not 0 < settings["defensive_portfolio_cap"] <= settings["portfolio_cap"] <= 1
            or settings["target_weight"] > settings["portfolio_cap"]
            or settings["defensive_target_weight"] > settings["defensive_portfolio_cap"]
            or settings["trim_weight"] > settings["target_weight"]
            or not 1 <= settings["max_holdings"] <= 5
            or not 1 <= settings["review_sessions"] < settings["expiry_sessions"] <= 121
            or settings["buy_limit_offset"] > Decimal("0.01")
            or settings["sell_limit_offset"] > Decimal("0.10")
            or not settings["sell_limit_offset"] <= settings["risk_sell_offset"] <= Decimal("0.10")):
        raise ValueError("策略四政策的仓位、期限或报价上限无效")
    return settings


def _wait(reason):
    return StrategyDecision(state="WAITING_INPUT", no_order_reason=reason,
                            reasons=({"kind": reason},))


def _series(item, as_of):
    values = item.get("adjusted_close", {})
    if not isinstance(values, dict):
        return {}
    output = {}
    for day, val in values.items():
        try:
            if session_date(day) <= as_of:
                output[day] = number(val, positive=True)
        except ValueError:
            continue
    return output


def _relative(prices, benchmark, first, last):
    own = prices[last]/prices[first]-1
    return own-(benchmark[last]/benchmark[first]-1) if first in benchmark and last in benchmark else own


def _market_conditions(bundle, sessions):
    benchmark = bundle.get("benchmark", {})
    base = _series(benchmark, sessions[-1]) if benchmark.get("state") == "READY" else {}
    last = sessions[-1]
    if len(sessions) < 20 or any(day not in base for day in sessions[-20:]):
        return {}, "BENCHMARK_UNAVAILABLE"
    if (base[last] < sum(base[day] for day in sessions[-20:])/20
            and base[last] < base[sessions[-6]]):
        return base, "BENCHMARK_DEFENSIVE"
    return base, "NORMAL"


def _turnover(item, sessions):
    by_day = {}
    for row in item.get("raw_bars", ()):
        day = row.get("date")
        if day not in sessions or str(row.get("tradestatus")) != "1":
            continue
        if day in by_day:
            # A duplicated price fact is not an extra valid trading-day sample.
            return None
        try:
            by_day[day] = number(row.get("amount"), positive=True)
        except ValueError:
            continue
    ordered = sorted(by_day)[-20:]
    return median(by_day[day] for day in ordered) if len(ordered) == 20 else None


def _quote(item, close, side, settings, *, original_limit=None, risk=False):
    execution = item.get("quote", {})
    if execution.get("state") != "READY":
        return None
    try:
        reference = number(execution.get("reference_close"), positive=True)
        if side == "BUY" and reference != close:
            return None  # A changed quote basis requires an explicit new verified comparison.
        offsets = {**settings, "sell_limit_offset": settings["risk_sell_offset"]} if risk else settings
        price = limit_price(reference, side, offsets)
        if original_limit is not None:
            price = min(price, original_limit)
        lower = number(execution.get("price_floor"), positive=True)
        upper = number(execution.get("price_ceiling"), positive=True)
        if not lower <= reference <= upper or not all(v == v.quantize(Decimal("0.01"))
                                                      for v in (lower, upper, price)):
            return None
        if price < lower and side == "BUY":
            return None
        if price > upper and side == "SELL":
            return None
        return min(price, upper) if side == "BUY" else max(price, lower)
    except (ValueError, ArithmeticError):
        return None


def _positions(rows):
    result = {}
    for row in rows:
        code = row["code"]
        total, sellable = integer(row["total_shares"]), integer(row["sellable_shares"])
        if code in result or sellable > total:
            raise ValueError("策略四持仓重复或可卖量超出持股")
        result[code] = row
    return {code: row for code, row in result.items() if row["total_shares"]}


def _pending(rows):
    orders, reserved, ids = {}, 0, set()
    for row in rows:
        code, side, identity = row["code"], row["side"], row["order_id"]
        quantity = integer(row["remaining_shares"], minimum=1)
        amount = integer(row["reserved_fen"])
        if (side not in {"BUY", "SELL"} or not isinstance(identity, str) or not identity
                or identity in ids or (side == "SELL" and amount) or (side == "BUY" and not amount)):
            raise ValueError("策略四未决订单或预留有误")
        ids.add(identity)
        sides = orders.setdefault(code, {"BUY": 0, "SELL": 0})
        sides[side] += quantity
        reserved += amount
    return orders, reserved


def _entry_history(rows):
    active, periods, ids = {}, {}, set()
    for row in rows:
        status = row["status"]
        code, period, identity = row["code"], session_date(row["period_end"]), row["event_id"]
        if (not isinstance(code, str) or not MAIN_BOARD.fullmatch(code)
                or status not in {"OPEN", "FILLED", "ENDED"} or not identity or identity in ids):
            raise ValueError("策略四历史事件无效")
        ids.add(identity)
        key = code, period
        stamp = aware_time(row["trigger_available_at"])
        prior = periods.get(key)
        if prior and aware_time(prior["trigger_available_at"]) == stamp:
            raise ValueError("策略四同期间历史顺序不明")
        if not prior or aware_time(prior["trigger_available_at"]) < stamp:
            periods[key] = row
        if status == "OPEN":
            if code in active:
                raise ValueError("同证券存在重复的开放买入意图")
            active[code] = row
    return active, periods


def _opening(signal, code, active, history, discovery_from, cutoff):
    notice = signal["notice"]
    period = session_date(notice.period)
    provider_id = notice.row.get("possible_same_announcement") or notice.row.get("document_id")
    if not provider_id:
        return None, None, "EVENT_ID_UNCONFIRMED"
    digest = policy_digest({"code": code, "period_end": period, "provider_id": provider_id,
                            "mode": signal["mode"], "range": signal["reference_range"]})
    current = active.get(code)
    if current:
        if not visible(current.get("trigger_available_at"), cutoff):
            return None, None, "PRIOR_EVENT_TIME_UNCONFIRMED"
        if current["publication_date"] < discovery_from:
            return None, None, "EXPIRED_ENTRY"
        if current["event_fingerprint"] != digest:
            return None, None, "OPEN_EVENT_CHANGED"
        return current, number(current["first_buy_limit"], positive=True), None
    previous = history.get((code, period))
    if previous:
        if (previous["status"] == "OPEN" or previous["event_fingerprint"] == digest
                or previous["event_id"] not in reference_ids(notice.check.get("new_event_after"))
                or aware_time(notice.row["available_at"]) <= aware_time(previous["trigger_available_at"])
                or signal["reference_range"][0] <= decimal(previous["reference_range"][1])
                or tuple(previous.get("basis", ())) != notice.basis("net_profit")):
            return None, None, "SAME_PERIOD_OR_UNPROVEN_NEW_EVENT"
    return {
        "code": code, "period_end": period, "event_id": "s4-" + digest[:32],
        "event_fingerprint": digest, "status": "OPEN", "mode": signal["mode"],
        "publication_date": notice.row["date"],
        "trigger_available_at": notice.row["available_at"], "trigger_observation_id": notice.identity,
        "trigger_category": notice.category,
        "reference_range": signal["reference_range"], "basis": notice.basis("net_profit"),
        "recurring_floor": (notice.metric("recurring_profit") or (None,))[0],
        "recurring_basis": notice.basis("recurring_profit"),
        "evidence": signal["evidence"], "invalidation": "WINDOW_EXIT_WITHDRAWAL_OR_MATERIAL_CHANGE",
    }, None, None


def _holding_alert(records, thesis):
    origin = aware_time(thesis["trigger_available_at"]) if thesis.get("trigger_available_at") else None
    signals = {}
    reports = [notice for notice in records if notice.category == "REPORT"]
    for notice in records:
        effect = notice.check.get("holding_effect")
        later = origin is not None and aware_time(notice.row["available_at"]) > origin
        if (effect in EXIT_EFFECTS and notice.category in EXIT_EFFECTS[effect]
                and ((effect == "MAJOR_RISK" and (origin is None or later))
                     or (later and thesis.get("event_id") in reference_ids(
                         notice.check.get("related_event_ids"))))):
            signals.setdefault(effect, notice.references)
        if (notice.category in {"REPORT", "EXPRESS", "CORRECTION"} and notice.period == thesis.get("period_end")
                and notice.basis("net_profit") and notice.basis("net_profit") == tuple(thesis.get("basis", ()))
                and later):
            value = notice.metric("net_profit")
            reference = thesis.get("reference_range")
            if value and reference and value[1] < decimal(reference[0]):
                signals.setdefault("GUIDANCE_DOWN", notice.references)
            if (value and reference and notice.category == "REPORT"
                    and thesis.get("trigger_category") == "FORECAST"
                    and decimal(reference[0]) <= value[0] <= value[1] <= decimal(reference[1])):
                signals.setdefault("FULFILLED", notice.references)
            recurring = notice.metric("recurring_profit")
            if (recurring and thesis.get("recurring_floor") is not None
                    and notice.basis("recurring_profit") == tuple(thesis.get("recurring_basis") or ())
                    and 0 < recurring[0] < decimal(thesis["recurring_floor"])):
                signals.setdefault("WEAKENED", notice.references)
            if (value and reference and value[0] > decimal(reference[1])
                    and recurring and thesis.get("recurring_floor") is not None
                    and notice.basis("recurring_profit") == tuple(thesis.get("recurring_basis") or ())
                    and recurring[0] >= decimal(thesis["recurring_floor"]) and recurring[0] > 0
                    and notice.check.get("operating_support") == "SUPPORTED"):
                signals.setdefault("CONTINUED", notice.references)
    if thesis.get("mode") == "SUSTAINED_IMPROVEMENT" and origin is not None:
        latest = next((report for report in reports if report.period and thesis.get("period_end")
                       and report.period >= thesis["period_end"] and
                       aware_time(report.row["available_at"]) > origin), None)
        if latest:
            profit = latest.comparison("recurring_profit", reports)
            if profit and profit[1] > 0:
                effect = ("OPERATING_MISS" if profit[0] < profit[1] else
                          "WEAKENED" if profit[0] == profit[1] else None)
                if effect:
                    signals.setdefault(effect, tuple(sorted(set(latest.references + profit[2]))))
                elif latest.check.get("operating_support") == "SUPPORTED":
                    signals.setdefault("CONTINUED", tuple(sorted(set(latest.references + profit[2]))))
    for effect in ("MAJOR_RISK", "WITHDRAWN", "GUIDANCE_DOWN", "OPERATING_MISS"):
        if effect in signals:
            return effect, signals[effect]
    if "FULFILLED" in signals and "CONTINUED" not in signals:
        return "FULFILLED", signals["FULFILLED"]
    if "WEAKENED" in signals:
        return "WEAKENED", signals["WEAKENED"]
    return ("CONTINUED", signals["CONTINUED"]) if "CONTINUED" in signals else (None, ())


def _age(thesis, sessions):
    date = thesis.get("entry_session")
    if not date or session_date(date) > sessions[-1]:
        return None
    if date in sessions:
        return len(sessions)-sessions.index(date)-1
    return len(sessions) if date < sessions[0] else None


def _holding(context, code, position, item, thesis, records, sessions, cutoff, settings, pending):
    current = position["total_shares"]
    if not visible(thesis.get("trigger_available_at"), cutoff):
        thesis = {}
    prior = thesis.get("exit_target")
    age = _age(thesis, sessions)
    effect, refs = _holding_alert(records, thesis)
    complete = (item.get("disclosures", {}).get("state") == "READY"
                and item.get("holding_review_complete") is True)
    decision = {"code": code, "action": "HOLD", "reason": "THESIS_UNCHANGED",
                "age_sessions": age, "review_due": age is not None and age >= settings["review_sessions"],
                "current_shares": current, "target_shares": current,
                "event_id": thesis.get("event_id"), "evidence": refs}
    if effect == "CONTINUED":
        decision["reason"] = "NEW_SUPPORT_CONFIRMED"
    exit_now = effect in {"MAJOR_RISK", "WITHDRAWN", "GUIDANCE_DOWN", "OPERATING_MISS"}
    if not exit_now and effect == "FULFILLED" and complete:
        exit_now = True
    if (not exit_now and complete and effect is None and age is not None
            and age >= settings["expiry_sessions"]):
        effect, exit_now = "CATALYST_EXPIRED", True

    if not exit_now and prior and not visible(prior.get("available_at"), cutoff):
        return {**decision, "action": "WAIT", "reason": "EXIT_TARGET_TIME_UNCONFIRMED"}, None, None
    if exit_now and (not prior or integer(prior["target_shares"]) > 0
                     or effect == "MAJOR_RISK" and prior.get("reason") != effect):
        target = {"target_shares": 0, "reason": effect, "evidence": refs,
                  "available_at": context.input_cutoff, "code": code, "event_id": thesis.get("event_id")}
    elif prior:
        target = prior
    else:
        target = None
    update = target if target is not prior else None
    if not thesis.get("event_id") and not target:
        return {**decision, "action": "WAIT", "reason": "HOLDING_THESIS_UNAVAILABLE"}, None, None
    try:
        close = number(item.get("close"), positive=True)
    except ValueError:
        close = None
    if target is None and close is not None and context.net_assets_fen > 0:
        weight = settings["trim_weight"] if effect == "WEAKENED" else settings["target_weight"]
        if money(close*current) > Decimal(context.net_assets_fen)*weight:
            retain = int((Decimal(context.net_assets_fen)*weight/100/close/100)
                         .to_integral_value(rounding=ROUND_FLOOR))*100
            if retain < current:
                target = update = {"target_shares": retain,
                                   "reason": effect if effect == "WEAKENED" else "POSITION_CAP",
                                   "evidence": refs, "available_at": context.input_cutoff,
                                   "code": code, "event_id": thesis.get("event_id")}
    if target is None:
        if not complete or close is None or effect == "FULFILLED" or age is None:
            return {**decision, "action": "WAIT", "reason": "HOLDING_EVIDENCE_PENDING"}, None, None
        return decision, None, None
    retained = min(current, integer(target["target_shares"]))
    plan = {**decision, "target_shares": retained, "action": "EXIT" if not retained else "TRIM",
            "reason": target["reason"], "evidence": target.get("evidence", ())}
    cap = max(0, current-retained-pending["SELL"])
    if cap == 0:
        reason = "EXIT_ALREADY_PENDING" if pending["SELL"] and current > retained else "TARGET_MET"
        return {**plan, "action": "HOLD", "reason": reason}, None, update
    if pending["BUY"] or close is None:
        return {**plan, "action": "WAIT", "reason": "EXIT_PENDING_OR_QUOTE_UNAVAILABLE"}, None, update
    price = _quote(item, close, "SELL", settings, risk=target["reason"] == "MAJOR_RISK")
    if price is None:
        return {**plan, "action": "WAIT", "reason": "EXIT_QUOTE_UNAVAILABLE"}, None, update
    # Sellable shares on the account are pre-reservation. Never re-use shares already on an order.
    available = max(0, position["sellable_shares"]-pending["SELL"])
    quantity, audit = sell_size(code, {**position, "sellable_shares": available},
                                cap, price, context.fee_policy, context.target_session)
    if not quantity:
        return {**plan, "action": "WAIT", "reason": "EXIT_NOT_SELLABLE"}, None, update
    return plan, {"code": code, "side": "SELL", "reason": target["reason"],
                  "quantity": quantity, "limit_price": price, "sizing": audit}, update


def _rank_signals(expected, feeds, context, sessions, benchmark, start, end, settings,
                  held, orders, active, history, *, earlier=False):
    ranked, issues = [], []
    needed = set(sessions)
    selected = context.input_bundle["strategy_four"].get("selected_new_issuers")
    for code, discovered in sorted(expected.items()):
        item = context.securities.get(code, {})
        if code in held or code in orders:
            issues.append({"code": code, "kind": "HOLDING_OR_PENDING_ORDER"})
            continue
        if item.get("eligibility") == "EXCLUDED":
            issues.append({"code": code, "kind": "INELIGIBLE"})
            continue
        if (selected is not None and code not in selected and code not in active
                and not item and len(selected) == 8 and len(set(selected)) == 8
                and set(selected) <= expected.keys()):
            issues.append({"code": code, "kind": "OUTSIDE_NEW_ISSUER_LIMIT",
                           "evidence": sorted(discovered)})
            continue
        records, conflict, seen = feeds[code]
        if conflict or not discovered <= seen or item.get("disclosures", {}).get("state") != "READY":
            issues.append({"code": code, "kind": "DISCLOSURE_INPUT_PENDING"})
            continue
        # Only ordinary new entries can be deferred on incomplete market inputs.
        # A missing original, conflict or protected event still needs review.
        def market_issue(kind):
            issue = {"code": code, "kind": kind}
            if code not in active and all(
                    r.category not in {"RISK", "WITHDRAWAL"} and not r.row.get("explicit_related")
                    and not r.row.get("revises_observation_id")
                    and (r.identity not in discovered or r.document is not None) for r in records):
                issue.update(disposition="NEW_CANDIDATE_REVIEW_PENDING", evidence=sorted(discovered))
            return issue

        if item.get("eligibility") != "READY":
            issues.append(market_issue("ELIGIBILITY_UNAVAILABLE"))
            continue
        historical = set()
        signal, reason = entry_signal(records, discovered, start, end, protected=code in active,
                                      historical_evidence=historical)
        if historical and reason != "HISTORICAL_RESTATEMENT_ONLY":
            issues.append({"code": code, "kind": "HISTORICAL_RESTATEMENT_ONLY",
                           "evidence": sorted(historical)})
        if not signal:
            if (code not in active and reason in {
                    "FINANCIAL_DOCUMENT_UNAVAILABLE", "CORRECTION_STAGE_UNCONFIRMED",
                    "FINANCIAL_BASIS_UNCONFIRMED", "GUIDANCE_NOT_COMPARABLE",
                    "TWO_REPORT_COMPARISONS_UNAVAILABLE", "UPGRADE_OPERATING_SUPPORT_UNCONFIRMED"}
                    and all(r.category not in {"RISK", "WITHDRAWAL"} and not r.row.get("explicit_related")
                            and not r.row.get("revises_observation_id")
                            and (r.identity not in discovered or r.document is not None) for r in records)):
                issues.append({"code": code, "kind": reason,
                               "disposition": "NEW_CANDIDATE_REVIEW_PENDING", "evidence": sorted(discovered | historical)})
                continue
            issues.append({"code": code, "kind": reason,
                           **({"evidence": sorted(historical)} if historical else {})})
            continue
        prices = _series(item, sessions[-1])
        closing, previous = sessions[-1], sessions[-6]
        try:
            close = number(item.get("close"), positive=True)
        except ValueError:
            close = None
        turnover = _turnover(item, needed)
        if close is None or closing not in prices or previous not in prices or turnover is None:
            issues.append(market_issue("PRICE_OR_TURNOVER_PENDING"))
            continue
        if turnover < settings["min_median_turnover_yuan"]:
            issues.append({"code": code, "kind": "LOW_TURNOVER"})
            continue
        current = signal["notice"]
        ref = current.check.get("event_reference_session")
        if current.row.get("publication_precision") == "DATE":
            # A verified trading-calendar row before the displayed disclosure date.
            ref = next((day for day in reversed(sessions) if day < current.row["date"]), None)
        elif ref not in needed or ref > current.row["date"]:
            ref = None
        if earlier and (ref not in prices or not benchmark or ref not in benchmark
                        or closing not in benchmark or prices[closing] > prices[ref]):
            issues.append({"code": code, "kind": "EARLIER_EVENT_PRICE_UNCONFIRMED_OR_HIGHER"})
            continue
        response = None
        if (signal["mode"] == "EARNINGS_UPGRADE" and ref in prices
                and (not benchmark or ref in benchmark)):
            response = _relative(prices, benchmark, ref, closing)
            if response >= signal["improvement"]:
                issues.append({"code": code, "kind": "EVENT_PRICE_ALREADY_REACTED",
                               "relative_return": response, "improvement": signal["improvement"]})
                continue
        event, original, reason = _opening(signal, code, active, history, start,
                                           aware_time(context.input_cutoff))
        if event is None:
            issues.append({"code": code, "kind": reason})
            continue
        price = _quote(item, close, "BUY", settings, original_limit=original)
        if price is None:
            issues.append(market_issue("BUY_QUOTE_UNAVAILABLE"))
            continue
        ranked.append({"code": code, "mode": signal["mode"], "improvement": signal["improvement"],
                       "rank_improvement": min(signal["improvement"], settings["ranking_growth_cap"]),
                       "relative_five_day": _relative(prices, benchmark, previous, closing),
                       "event_reference_session": ref, "event_relative_return": response,
                       "median_turnover_yuan": turnover, "limit_price": price,
                       "raw_close": close, "event": event, "is_new": original is None})
    return sorted(ranked, key=lambda v: (v["mode"] != "EARNINGS_UPGRADE",
                  -v["rank_improvement"], v["relative_five_day"], v["code"])), issues


_WAITING = {"ELIGIBILITY_UNAVAILABLE", "DISCLOSURE_INPUT_PENDING", "CURRENT_NOTICE_UNAVAILABLE",
            "FINANCIAL_DOCUMENT_UNAVAILABLE", "CORRECTION_STAGE_UNCONFIRMED",
            "WITHDRAWAL_OR_LINK_PENDING", "FINANCIAL_BASIS_UNCONFIRMED", "GUIDANCE_NOT_COMPARABLE",
            "GUIDANCE_HISTORY_UNCONFIRMED", "PRICE_OR_TURNOVER_PENDING", "EVENT_ID_UNCONFIRMED",
            "BUY_QUOTE_UNAVAILABLE", "PRIOR_EVENT_TIME_UNCONFIRMED", "OPEN_EVENT_CHANGED",
            "TWO_REPORT_COMPARISONS_UNAVAILABLE",
            "UPGRADE_OPERATING_SUPPORT_UNCONFIRMED"}


def _requires_input(issue):
    return issue["kind"] in _WAITING and issue.get("disposition") != "NEW_CANDIDATE_REVIEW_PENDING"


def plan(context: PlanningContext) -> StrategyDecision:
    """Evaluate a fixed point-in-time projection without touching I/O or global state."""
    with localcontext() as arithmetic:
        arithmetic.prec = 34
        return _plan(context)


def _plan(context):
    if context.strategy_id != STRATEGY_ID or context.parent_task is not None:
        raise ValueError("策略四须使用独立的按日事件输入")
    target, as_of = session_date(context.target_session), session_date(context.market_as_of)
    cutoff = aware_time(context.input_cutoff).astimezone(SHANGHAI)
    generated = aware_time(context.generated_at)
    bundle = context.input_bundle.get("strategy_four", {})
    if bundle.get("frozen") is True:
        return _wait("TARGET_ALREADY_FROZEN")
    if (generated >= aware_time(target+"T09:00:00+08:00")
            or cutoff >= aware_time(target+"T09:00:00+08:00")):
        return _wait("MISSED_CUTOFF")
    if cutoff > generated or as_of >= target:
        return _wait("INVALID_PLANNING_TIMES")
    if cutoff < aware_time(as_of+"T18:10:00+08:00"):
        return _wait("MARKET_DAY_NOT_COMPLETE")
    if bundle.get("schema_version") != 1:
        return _wait("STRATEGY_FOUR_INPUT_REQUIRED")
    sessions = tuple(session_date(day) for day in bundle.get("sessions", ()))
    if (len(sessions) < 3 or sessions[-1] != as_of or
            tuple(sorted(set(sessions))) != sessions or bundle.get("next_session") != target
            or tuple(context.task_sessions) not in {(), (target,)}):
        return _wait("TRADING_CALENDAR_UNAVAILABLE")
    settings = _parameters(context.policy.get("parameters", {}))
    held = _positions(context.account["positions"])
    pending_known = isinstance(bundle.get("pending_orders"), (tuple, list))
    orders, reserved = _pending(bundle.get("pending_orders", ())) if pending_known else ({}, 0)
    active, history = _entry_history(bundle.get("entry_history", ()))
    current_start, current_end = sessions[-3], cutoff.date().isoformat()
    expected = discovery_window(bundle.get("discovery", {}), current_start, current_end, cutoff)
    earlier = {}
    use_earlier = settings.get("discovery_sessions") == 5 and len(sessions) >= 5
    if use_earlier and expected is not None:
        earlier_start = sessions[-5]
        earlier_end = (date.fromisoformat(current_start) - timedelta(days=1)).isoformat()
        earlier = discovery_window(bundle.get("earlier_discovery", {}), earlier_start, earlier_end, cutoff)
    codes = held.keys() | (expected or {}).keys() | active.keys() | (earlier or {}).keys()
    feeds = {code: notices(context.securities.get(code, {}), code, cutoff) for code in sorted(codes)}
    benchmark, regime = _market_conditions(bundle, sessions)
    nav = integer(context.net_assets_fen)
    cash = integer(context.account["available_cash_fen"])
    if "cash_fen" in context.account and cash+reserved > integer(context.account["cash_fen"]):
        raise ValueError("可用资金和预留超过账面现金")
    intents, decisions, changes, targets, reasons, retired = [], [], [], [], [], set()
    exposure = reserved
    exposure_known = True
    blank_order = {"BUY": 0, "SELL": 0}
    for code, position in sorted(held.items()):
        item = context.securities.get(code, {})
        try:
            exposure += money(number(item.get("close"), positive=True)*position["total_shares"])
        except ValueError:
            exposure_known = False
        thesis = bundle.get("holding_theses", {}).get(code, {})
        records, conflict, _ = feeds[code]
        # Uncertain alias facts cannot trigger an exit. Inputs may still include unrelated proved risk.
        if conflict:
            records = [r for r in records if not r.row.get("possible_same_announcement")]
            coverage = {**item.get("disclosures", {}), "state": "PARTIAL"}
            item = {**item, "disclosures": coverage}
        decision, intent, change = _holding(
            context, code, position, item, thesis, records, sessions, cutoff, settings,
            orders.get(code, blank_order))
        if intent and not pending_known:
            decision, intent = {**decision, "action": "WAIT", "reason": "PENDING_ORDERS_UNAVAILABLE"}, None
        decisions.append(decision)
        if decision["action"] == "WAIT":
            reasons.append({"code": code, "kind": decision["reason"]})
        if change:
            changes.append({"kind": "SET_EXIT_TARGET", **change})
        if intent:
            intents.append(intent)
            targets.append(decision)
    intents.sort(key=lambda item: (item["reason"] not in {
        "MAJOR_RISK", "WITHDRAWN", "GUIDANCE_DOWN", "OPERATING_MISS", "FULFILLED", "CATALYST_EXPIRED"},
        item["reason"] != "MAJOR_RISK", item["code"]))

    for code, event in sorted(active.items()):
        if not visible(event["trigger_available_at"], cutoff):
            reasons.append({"code": code, "kind": "PRIOR_EVENT_TIME_UNCONFIRMED"})
            continue
        observed, conflict, _ = feeds[code]
        change, change_refs = _holding_alert(observed, event) if not conflict else (None, ())
        successor = next((r for r in observed
                          if r.period == event["period_end"]
                          and r.basis("net_profit") == tuple(event.get("basis", ()))
                          and event["event_id"] in reference_ids(r.check.get("related_event_ids"))
                          and aware_time(r.row["available_at"]) > aware_time(event["trigger_available_at"])
                          and r.metric("net_profit") is not None
                          and r.metric("net_profit") != tuple(map(decimal, event["reference_range"]))), None)
        closure = None
        if change in {"WITHDRAWN", "GUIDANCE_DOWN", "OPERATING_MISS", "FULFILLED", "MAJOR_RISK"}:
            closure = change
        elif successor and not conflict:
            closure, change_refs = "MATERIAL_EVENT_CHANGE", successor.references
        elif session_date(event["publication_date"]) < current_start:
            closure, change_refs = "DISCOVERY_WINDOW_EXPIRED", event.get("evidence", ())
        if closure:
            retired.add(code)
            changes.append({"kind": "END_ENTRY", "code": code, "event_id": event["event_id"],
                            "reason": closure, "evidence": change_refs})

    ranked, exclusions = [], []
    if expected is None:
        reasons.append({"kind": "DISCOVERY_COVERAGE_PENDING"})
    elif not pending_known or not exposure_known or len(sessions) < 6:
        reasons.append({"kind": "ACCOUNT_OR_PRICE_INPUT_PENDING"})
    elif nav > 0:
        ranked, exclusions = _rank_signals(
            {code: ids for code, ids in expected.items() if code not in retired}, feeds,
            context, sessions, benchmark, current_start, current_end, settings, held,
            orders, active, history)

    earlier_audit = {}
    if use_earlier:
        older_ranking, older_exclusions = [], []
        if (earlier and expected is not None and not reasons and nav > 0
                and not any(_requires_input(issue) for issue in exclusions)):
            # An earlier unresolved filing may be considered later. Only fully proved new
            # issuers can consume vacant slots after all current-window candidates.
            eligible = {code: ids for code, ids in earlier.items()
                        if code not in expected and code not in held and code not in orders
                        and code not in active and code not in retired
                        and code in bundle.get("selected_new_issuers", ())}
            older_ranking, older_exclusions = _rank_signals(eligible, feeds, context, sessions,
                benchmark, earlier_start, current_end, settings, held, orders, active, history, earlier=True)
            ranked.extend(older_ranking)
        earlier_audit = {"earlier_discovery": {"start": sessions[-5], "main_start": current_start,
                         "complete": earlier is not None and expected is not None,
                         "candidate_count": len(earlier or {}),
                         "ranked_codes": [row["code"] for row in older_ranking], "exclusions": older_exclusions}}
    holdings = set(held) | {code for code, sides in orders.items() if sides["BUY"]}
    weight = settings["target_weight" if regime == "NORMAL" else "defensive_target_weight"]
    limit = settings["portfolio_cap" if regime == "NORMAL" else "defensive_portfolio_cap"]
    cap = int((nav*limit).to_integral_value(rounding=ROUND_FLOOR))
    per_code = int((nav*weight).to_integral_value(rounding=ROUND_FLOOR))
    buy_cash_spent = 0
    for candidate in ranked:
        code = candidate["code"]
        if len(holdings) >= settings["max_holdings"]:
            exclusions.append({"code": code, "kind": "HOLDING_SLOTS_FULL"})
            continue
        budget = max(0, min(cash-buy_cash_spent, cap-exposure, per_code))
        price = candidate["limit_price"]
        quantity, size = buy_size(code, budget, price, context.fee_policy, target)
        if not quantity:
            exclusions.append({"code": code, "kind": "INSUFFICIENT_CASH_OR_EXPOSURE"})
            continue
        committed = size["committed_cash_fen"]
        buy_cash_spent += committed
        exposure += committed
        holdings.add(code)
        event = candidate["event"]
        if candidate["is_new"]:
            changes.append({"kind": "OPEN_ENTRY", **event, "first_buy_limit": price,
                            "first_reference_close": candidate["raw_close"]})
        targets.append({"code": code, "action": "BUY", "event_id": event["event_id"],
                        "target_shares": quantity, "target_value_fen": per_code,
                        "evidence": event["evidence"]})
        intents.append({"code": code, "side": "BUY", "reason": candidate["mode"],
                        "quantity": quantity, "limit_price": price, "event_id": event["event_id"],
                        "sizing": size})
    reasons.extend(issue for issue in exclusions if _requires_input(issue))
    audit = {**earlier_audit, "parameters": settings, "market_regime": regime, "discovery_start": current_start,
             "discovery_end": current_end, "discovery_complete": expected is not None,
             "holding_decisions": decisions, "ranking": ranked, "exclusions": exclusions,
             "proposed_event_changes": changes, "cash_fen": cash, "reserved_fen": reserved,
             "buy_committed_fen": buy_cash_spent, "portfolio_with_commitments_fen": exposure,
             "sizing": []}
    for index, intent in enumerate(intents):
        intent["order_index"] = index
        audit["sizing"].append({"code": intent["code"], "side": intent["side"], "order_index": index,
                                "event_id": intent.pop("event_id", None),
                                **intent.pop("sizing")})
    return StrategyDecision(
        state="WAITING_INPUT" if reasons and not intents else "READY",
        ordered_intents=tuple(to_wire(intents)),
        no_order_reason=None if intents else "INPUT_PENDING" if reasons else "NO_ACTIONABLE_TARGETS",
        calculation=to_wire(audit), targets=tuple(to_wire(targets)), reasons=tuple(to_wire(reasons)))


class InformationDrivenStrategy:
    def plan(self, context: PlanningContext) -> StrategyDecision:
        return plan(context)
