"""Read-only Strategy Four event continuation anchored in existing ledger originals."""

from copy import deepcopy

from china_stock_sim.common.decisions import normalize_decision_ref
from china_stock_sim.common.fees import (
    ExecutionSupportError,
    aware_time,
    integer,
    number,
    session_date,
)
from china_stock_sim.common.policies import load_policy_bundle, policy_digest
from china_stock_sim.common.strategy_four_market import MarketProjection, assemble_market
from china_stock_sim.common.wire import to_wire
from china_stock_sim.ledger.decision_evidence import read_business_document
from china_stock_sim.strategies.strategy_four import STRATEGY_ID
from china_stock_sim.strategies.strategy_four_contract import _validated_state

ACTIVE_ORDER_STATES = {"PENDING", "WAITING_DATA"}


def project_resources(snapshot, target):
    account = snapshot["account"]
    pending, reserves = [], {}
    seen = set()
    for row in snapshot["orders"]:
        if row.get("status") not in ACTIVE_ORDER_STATES:
            continue
        side, code, identity = row["side"], row["code"], row["order_id"]
        quantity = integer(row["quantity"], minimum=1)
        amount = integer(row.get("reserved_cash_fen", 0))
        shares = integer(row.get("reserved_shares", 0))
        if (
            side not in {"BUY", "SELL"}
            or not identity
            or identity in seen
            or (side == "BUY" and (shares or not amount))
            or (side == "SELL" and (amount or shares != quantity))
        ):
            raise ValueError("未决订单与账本预留不符")
        seen.add(identity)
        if shares:
            reserves[code] = reserves.get(code, 0) + shares
        pending.append(
            {
                "order_id": identity,
                "code": code,
                "side": side,
                "remaining_shares": quantity,
                "reserved_fen": amount,
            }
        )
    if sum(row["reserved_fen"] for row in pending) != integer(account["reserved_cash_fen"]):
        raise ValueError("未决买单与账本现金预留不符")
    cash, usable = integer(account["cash_fen"]), integer(account["available_cash_fen"])
    taxes = integer(account["tax_reserved_fen"])
    if usable != max(0, cash - account["reserved_cash_fen"] - taxes):
        raise ValueError("可用资金与账本现金及税款预留不符")
    positions, codes = [], set()
    for position in account["positions"]:
        code = position["code"]
        shares = integer(position["total_shares"], minimum=1)
        net = integer(position["sellable_shares"])
        reserved = integer(position["reserved_shares"])
        if code in codes or reserved != reserves.pop(code, 0):
            raise ValueError("持仓与未决卖单预留不符")
        codes.add(code)
        lots = position["lots"]
        gross = sum(
            integer(lot["quantity"])
            for lot in lots
            if lot.get("sellable_date") and session_date(lot["sellable_date"]) <= target
        )
        if (
            sum(integer(lot["quantity"]) for lot in lots) != shares
            or gross < reserved
            or net != gross - reserved
            or any(lot.get("code") != code for lot in lots)
        ):
            raise ValueError("持仓批次与预留前后可卖股数不符")
        positions.append({"code": code, "total_shares": shares, "sellable_shares": gross})
    if reserves:
        raise ValueError("书面卖出预留缺少相应持仓")
    return sorted(positions, key=lambda row: row["code"]), sorted(
        pending, key=lambda row: row["order_id"]
    )


def _previous_core(ledger, root, account_id, locator, cutoff):
    plan = ledger.get_plan(account_id, target_session=locator["target_session"])
    if (
        not plan
        or plan["plan_id"] != locator["plan_id"]
        or plan["account_id"] != account_id
        or plan["target_session"] != locator["target_session"]
        or plan["strategy_id"] != "S4"
        or plan.get("provenance_mode") != "STRATEGY"
    ):
        raise ValueError("缺少已核策略四冻结计划")
    frozen = aware_time(plan["frozen_at"])
    input_cutoff = aware_time(plan["input_cutoff"])
    if (
        input_cutoff > frozen
        or frozen > cutoff
        or frozen >= aware_time(plan["target_session"] + "T09:00:00+08:00")
    ):
        raise ValueError("原计划的取证、冻结或可知时点不一致")
    ref = normalize_decision_ref(plan.get("decision_ref"))
    binding = ledger.get_strategy_decision_binding(account_id, decision_id=ref["decision_id"])
    if (
        not binding
        or binding.get("state") != "FROZEN"
        or binding.get("plan_id") != plan["plan_id"]
        or binding.get("decision_ref") != ref
    ):
        raise ValueError("原计划与已冻结策略决策不匹配")
    core, _ = read_business_document(root, ref["decision_core"])
    proposal, inputs, policy = core["proposal"], core["input_bundle"], core["account_policy"]
    if (
        core["schema_version"] != 1
        or core["decision_id"] != ref["decision_id"]
        or core["strategy_implementation_hash"] != ref["strategy_implementation_hash"]
        or inputs["definition"]["implementation_hash"] != ref["strategy_implementation_hash"]
        or proposal["account_id"] != account_id
        or proposal["strategy_id"] != "S4"
        or proposal["strategy_version"] != plan["strategy_version"]
        or proposal["target_session"] != plan["target_session"]
        or aware_time(proposal["input_cutoff"]) != input_cutoff
        or policy_digest(inputs) != ref["input_hash"]
        or policy["policy_id"] != ref["account_policy_id"]
        or policy_digest(policy) != ref["account_policy_hash"]
    ):
        raise ValueError("原决策材料与冻结输入不匹配")
    state = core["calculation"]["strategy_four_event_state"]
    checked = _validated_state(
        state,
        account_id=account_id,
        target=plan["target_session"],
        input_hash=ref["input_hash"],
        policy_hash=ref["account_policy_hash"],
        cutoff=input_cutoff,
    )
    buys = {order["code"] for order in proposal["ordered_intents"] if order["side"] == "BUY"}
    if buys != set(state["buy_events"]):
        raise ValueError("交接载荷与已核买入提案不一致")
    return plan, state, checked


def resume(ledger, root, snapshot, target, day, cutoff):
    account_id = snapshot["account"]["account_id"]
    locators = [p for p in snapshot["plans"] if p.get("target_session", target) < target]
    if not locators:
        if snapshot["account"]["positions"] or snapshot["orders"] or snapshot["fills"]:
            raise ValueError("经济事实缺少策略四已核原计划")
        return {"entry_history": [], "holding_theses": {}, "prior_plan": None}
    latest = max(locators, key=lambda row: row["target_session"])
    plan, state, entries = _previous_core(ledger, root, account_id, latest, cutoff)
    if plan["target_session"] > day:
        raise ValueError("上一计划尚未到完成交易日")
    entries = deepcopy(entries)
    holdings = {row["code"]: row for row in snapshot["account"]["positions"]}
    theses = {code: item for code, item in state["holding_theses"].items() if code in holdings}
    orders = {o["order_id"]: o for o in snapshot["orders"] if o["plan_id"] == plan["plan_id"]}
    fills = {row["order_id"]: row for row in snapshot["fills"] if row["plan_id"] == plan["plan_id"]}
    if set(plan["order_ids"]) != set(orders):
        raise ValueError("原冻结订单和当前账本投影不一致")
    for order in orders.values():
        if order["side"] != "BUY":
            continue
        identity = state["buy_events"].get(order["code"])
        event = entries.get(identity)
        if (
            not event
            or order["target_session"] != plan["target_session"]
            or number(order["limit_price"], positive=True)
            > number(event["first_buy_limit"], positive=True)
        ):
            raise ValueError("已冻结买单缺少对应续办事件")
        if order["status"] != "FILLED":
            if order["order_id"] in fills:
                raise ValueError("未成交状态与实际流水不符")
            continue
        fill = fills.get(order["order_id"])
        if (
            not fill
            or fill["code"] != order["code"]
            or fill["side"] != "BUY"
            or fill["effective_date"] != order["target_session"]
            or fill["quantity"] != order["quantity"]
            or aware_time(fill["processed_at"]) > cutoff
        ):
            raise ValueError("原买单缺少已入账成交证明")
        event["status"] = "FILLED"
        code = order["code"]
        if code in holdings:
            if code in theses or not any(
                lot.get("source_order_id") == order["order_id"] for lot in holdings[code]["lots"]
            ):
                raise ValueError("实际持仓批次与成交事件不匹配")
            theses[code] = {**event, "entry_session": fill["effective_date"]}
    if set(holdings) != set(theses):
        raise ValueError("实际持仓缺少已核策略事件")
    return {
        "entry_history": sorted(entries.values(), key=lambda row: row["event_id"]),
        "holding_theses": theses,
        "prior_plan": {
            "plan_id": plan["plan_id"],
            "target_session": plan["target_session"],
            "plan_hash": plan["plan_hash"],
            "input_cutoff": plan["input_cutoff"],
            "decision_id": plan["decision_ref"]["decision_id"],
            "decision_core_hash": plan["decision_ref"]["decision_core"]["content_hash"],
        },
    }


def _valuation(account, snapshot, day, target):
    statements = [row for row in snapshot["statements"] if row["session"] == day]
    if statements:
        statement = max(statements, key=lambda row: row.get("statement_revision", 0))
        if (
            statement.get("accounting_status") == "COMPLETE"
            and statement.get("valuation_status") == "FINAL"
            and type(statement.get("net_assets_fen")) is int
            and statement["net_assets_fen"] >= 0
        ):
            return statement["net_assets_fen"], statement
        return None
    if (
        account.get("simulation_start_session") == target
        and not account["positions"]
        and not any(
            snapshot.get(key) for key in ("plans", "orders", "fills", "entitlements", "cases")
        )
        and account["cash_fen"] == account["initial_cash_fen"] == account["available_cash_fen"]
    ):
        return integer(account["available_cash_fen"]), {
            "basis": "INITIAL_CONFIRMED_CASH",
            "cash_fen": account["available_cash_fen"],
        }
    return None


def planning_bundle(
    settings, market_reader, ledger, snapshot, policy_row, expected, target, cutoff, *, generated_at
):
    """Use the exact same projections in preview and ledger admission."""
    account = snapshot["account"]
    account_id = account["account_id"]
    projection = MarketProjection(market_reader, cutoff)
    prev = projection.read("calendar_operation", operation="previous_session", day=target)
    if not prev.ready or not prev.observation_ids:
        raise ExecutionSupportError("WAITING_INPUT", "CALENDAR_UNAVAILABLE")
    day = session_date(prev.data)
    if cutoff < aware_time(day + "T18:10:00+08:00"):
        raise ExecutionSupportError("WAITING_INPUT", "MARKET_DAY_NOT_COMPLETE")
    next_session = projection.read("calendar_operation", operation="next_session", day=day)
    if not next_session.ready or not next_session.observation_ids or next_session.data != target:
        raise ExecutionSupportError("WAITING_INPUT", "NEXT_REAL_SESSION_UNCONFIRMED")
    valuation = _valuation(account, snapshot, day, target)
    if valuation is None:
        raise ExecutionSupportError("WAITING_INPUT", "FINAL_NAV_REQUIRED")
    assets, nav_evidence = valuation
    positions, pending = project_resources(snapshot, target)
    event_state = resume(ledger, settings.root, snapshot, target, day, cutoff)
    try:
        rules = load_policy_bundle(
            settings.root / "configs/execution_rules.toml",
            target_session=target,
            knowledge_cutoff=cutoff,
            execution_policy=settings.raw["execution"],
            fee_policy=settings.raw["fees"],
        )
    except (ExecutionSupportError, OSError) as exc:
        raise ExecutionSupportError(
            "WAITING_INPUT", "TARGET_QUOTE_RULES_UNAVAILABLE", detail=str(exc)
        ) from exc
    market = assemble_market(projection, target, day, positions, pending, event_state, rules,
                             discovery_sessions=policy_row["policy"]["parameters"].get("discovery_sessions", 3))
    if market is None:
        raise ExecutionSupportError("WAITING_INPUT", "STRATEGY_WINDOW_UNAVAILABLE")
    now = generated_at()
    return to_wire(
        {
            "schema_version": 1,
            "scope": "S4_READ_ONLY_PREVIEW",
            "definition": expected,
            "account_revision": account["account_revision"],
            "account_state_id": account["state_id"],
            "account_snapshot": account,
            "policy_hash": policy_row["policy_hash"],
            "policy_evidence": {
                "policy_id": policy_row["policy_id"],
                "document": policy_row["document"],
            },
            "nav_evidence": nav_evidence,
            "data_evidence": [q for q in projection.evidence if q["method"] != "disclosures"],
            "disclosure_evidence": [q for q in projection.evidence if q["method"] == "disclosures"],
            "market_snapshot_ids": [],
            "quote_rules": rules,
            "context": {
                "account_id": account_id,
                "strategy_id": STRATEGY_ID,
                "target_session": target,
                "market_as_of": day,
                "input_cutoff": cutoff.isoformat(),
                "generated_at": now.isoformat(),
                "account": {
                    "cash_fen": account["cash_fen"],
                    "available_cash_fen": account["available_cash_fen"],
                    "positions": positions,
                },
                "policy": policy_row["policy"],
                "net_assets_fen": assets,
                "securities": market["securities"],
                "fee_policy": settings.raw["fees"],
                "task_sessions": [target],
            },
            "strategy_four": {
                "schema_version": 1,
                "next_session": target,
                "sessions": market["sessions"],
                "selected_new_issuers": market["selected_new_issuers"],
                "discovery": market["discovery"],
                **({"earlier_discovery": market["earlier_discovery"]} if "earlier_discovery" in market else {}),
                "benchmark": market["benchmark"],
                "pending_orders": pending,
                **event_state,
            },
        }
    )
