"""Pool-independent validation under the S4 policy and frozen-decision contract."""

from china_stock_sim.common.fees import ExecutionSupportError, session_date
from china_stock_sim.common.plan_validation import (
    DefaultPlanValidator,
    _events_issue,
    _flag,
    _one_row,
    _Pending,
)
from china_stock_sim.common.planning_evidence import _query
from china_stock_sim.strategies.strategy_four_facts import MAIN_BOARD


def collect_market(reader, proposal):
    cutoff = proposal["input_cutoff"]
    day, target = proposal["market_as_of"], proposal["target_session"]
    orders = proposal["ordered_intents"]
    queries = []

    def query(method, **kwargs):
        queries.append(_query(reader, method, knowledge_cutoff=cutoff, **kwargs))

    query("calendar_operation", operation="previous_session", day=target)
    query("calendar", start=target, end=target)
    if any(order["side"] == "BUY" for order in orders):
        query("calendar_operation", operation="window", day=day, size=121)
    for code in dict.fromkeys(order["code"] for order in orders):
        query("prices", code=code, start=day, end=day)
        query("security", code=code)
        query("events", code=code)
        query("event_coverage", code=code, start=day, end=day)
    return tuple(queries)


class StrategyFourPlanValidator(DefaultPlanValidator):
    def _validate(self, proposal, account, evidence, bundle, now, result):
        if (
            proposal["strategy_id"] != "S4"
            or account.get("strategy_id") != "S4"
            or proposal["provenance_mode"] != "STRATEGY"
            or proposal.get("rebalance_task_id")
            or any(
                order.get("side") not in {"BUY", "SELL"} for order in proposal["ordered_intents"]
            )
        ):
            raise ExecutionSupportError("INVALID_INPUT", "策略四须使用已经绑定的独立策略提案")
        super()._validate(proposal, account, evidence, bundle, now, result)
        if result["status"] == "VALID" and len(result["accepted_orders"]) != len(
            proposal["ordered_intents"]
        ):
            raise ExecutionSupportError("INVALID_PLAN", "策略四原意图必须与冻结订单逐笔一致")

    def _qualification(self, intent, ev, day, target, cutoff):
        code = intent["code"]
        if MAIN_BOARD.fullmatch(code) is None:
            return "NOT_MAIN_BOARD"
        # The original SELL path verifies base tradability and raw pricing without consulting a pool.
        reason = super()._qualification({**intent, "side": "SELL"}, ev, day, target, cutoff)
        if reason or intent["side"] == "SELL":
            return reason
        security = _one_row(ev.get("security", code=code), code)
        bar = _one_row(ev.get("prices", code=code, start=day, end=day), code, day)
        if (
            security.get("delisting_start_date")
            and session_date(security["delisting_start_date"]) <= target
        ):
            return "DELISTING"
        if _flag(security.get("source_status")) != 1:
            return "SECURITY_NOT_TRADABLE"
        st = _flag(bar.get("isST"))
        if st is None:
            raise _Pending("ST_STATUS_UNKNOWN", code=code)
        if st:
            return "ST"
        if _flag(bar.get("tradestatus")) == 0:
            return "SUSPENDED"
        sessions = ev.get("calendar_operation", operation="window", day=day, size=121)
        if (
            not isinstance(sessions, list)
            or len(sessions) != 121
            or sessions != sorted(set(sessions))
            or sessions[-1] != day
        ):
            raise _Pending("LISTING_WINDOW_UNKNOWN", code=code)
        if session_date(security["listed"]) > sessions[0]:
            return "NEW_LISTING"
        coverage = ev.get("event_coverage", code=code, start=day, end=day)
        if not isinstance(coverage, dict) or coverage.get("complete") is not True:
            raise _Pending("EVENT_COVERAGE_UNKNOWN", code=code)
        return _events_issue(ev.get("events", conflict=True, code=code), code, day, target, cutoff)
