"""Bounded public fields selected from a verified S4 decision original."""

from datetime import date

from china_stock_sim.strategies.strategy_four_facts import MAIN_BOARD

ACTIONS = {"BUY": "买入", "HOLD": "持有", "TRIM": "减仓", "EXIT": "退出", "WAIT": "待核"}
CAUSES = {
    "GUIDANCE_UPGRADE": "同期间业绩上修",
    "EARNINGS_UPGRADE": "同期间业绩上修",
    "SUSTAINED_IMPROVEMENT": "持续经营改善",
    "MAJOR_RISK": "已确认重大风险",
    "WITHDRAWN": "原依据撤回",
    "GUIDANCE_DOWN": "业绩依据下修",
    "OPERATING_MISS": "经营兑现低于预期",
    "WEAKENED": "依据转弱",
    "FULFILLED": "依据已兑现",
    "CONTINUED": "有新依据支持",
    "NEW_SUPPORT_CONFIRMED": "有新依据支持",
    "THESIS_UNCHANGED": "原依据仍有效",
    "CATALYST_EXPIRED": "持仓达到复盘退出条件",
}
ANNOUNCEMENTS = {
    "FORECAST": "业绩预告",
    "EXPRESS": "业绩快报",
    "REPORT": "财务报告",
    "CORRECTION": "更正",
    "RISK": "风险公告",
    "WITHDRAWAL": "撤回公告",
}


def _day(value):
    try:
        return (
            value
            if isinstance(value, str) and date.fromisoformat(value).isoformat() == value
            else None
        )
    except ValueError:
        return None


def _notice(kind, day):
    label, day = ANNOUNCEMENTS.get(kind), _day(day)
    return label + " · " + day if label and day else None


def decision_summary(core):
    calc = core["calculation"]
    state = calc.get("strategy_four_event_state", {})
    bundle = core["input_bundle"]
    market = bundle["context"]["securities"]
    events = {event["event_id"]: event for event in state.get("entry_history", [])}
    actions = calc.get("holding_decisions", [])[:16] + [
        {
            "code": row["code"],
            "action": "BUY",
            "reason": row["reason"],
            "event_id": state.get("buy_events", {}).get(row["code"]),
        }
        for row in core["proposal"]["ordered_intents"][:16]
        if row["side"] == "BUY"
    ]
    rows = []
    for action in actions[:16]:
        code, kind = action.get("code"), ACTIONS.get(action.get("action"))
        if not isinstance(code, str) or not MAIN_BOARD.fullmatch(code) or not kind:
            continue
        event = events.get(action.get("event_id"), {})
        refs = set(action.get("evidence", ())) - {event.get("trigger_observation_id")}
        disclosure = (market.get(code, {}).get("disclosures", {}).get("data") or {}).get(
            "notices", ()
        )
        updates = [
            _notice(row.get("category"), row.get("date"))
            for row in disclosure[:500]
            if row.get("observation_id") in refs
        ]
        rows.append(
            {
                "code": code,
                "action": kind,
                "reason": CAUSES.get(action.get("reason"), "详见冻结审计"),
                "trigger": _notice(event.get("trigger_category"), event.get("publication_date")),
                "period": _day(event.get("period_end")),
                "update": next((item for item in updates if item), None),
            }
        )
    return rows
