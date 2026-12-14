"""Shared identities and fixed-input calculation for Strategy Four."""

from copy import deepcopy
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

from china_stock_sim.common.fees import aware_time, session_date
from china_stock_sim.common.plan_validation import normalize_proposal
from china_stock_sim.common.policies import policy_digest
from china_stock_sim.common.wire import reject_credentials, to_wire
from china_stock_sim.strategies.base import PlanningContext
from china_stock_sim.strategies.strategy_four import DEFAULTS, STRATEGY_ID, plan
from china_stock_sim.strategies.strategy_four_facts import MAIN_BOARD

STRATEGY_VERSION = "S4-implementation-1"
_IMPLEMENTATION_FILES = (
    "application/strategy_four.py",
    "application/execution.py",
    "common/strategy_four_market.py",
    "ledger/strategy_four_planning.py",
    "ledger/strategy_four_admission.py",
    "ledger/account_policies.py",
    "ledger/strategy_decisions.py",
    "ledger/trading.py",
    "common/strategy_four_execution.py",
    "strategies/strategy_four_contract.py",
    "application/strategy_inputs.py",
    "strategies/strategy_four.py",
    "strategies/strategy_four_facts.py",
    "strategies/base.py",
    "strategies/sizing.py",
    "common/decisions.py",
    "common/fees.py",
    "common/plan_validation.py",
    "common/policies.py",
    "common/sizing.py",
    "common/wire.py",
    "market/signals.py",
)


def definition():
    source = Path(__file__).resolve().parents[1]
    sources = {
        path: sha256((source / path).read_bytes()).hexdigest() for path in _IMPLEMENTATION_FILES
    }
    contract = {
        "strategy_id": STRATEGY_ID,
        "strategy_version": STRATEGY_VERSION,
        "uses_model": False,
        "defaults": dict(DEFAULTS),
    }
    return {
        **contract,
        "implementation_hash": policy_digest({"contract": contract, "sources": sources}),
        "implementation_scope": "strategy_four_sources",
    }


def _state(state, reason, **details):
    return {"state": state, "reasons": [{"kind": reason}], **details}


def _validated_state(state, *, account_id, target, input_hash, policy_hash, cutoff):
    if (
        not isinstance(state, dict)
        or state.get("schema_version") != 1
        or state.get("account_id") != account_id
        or state.get("target_session") != target
        or state.get("input_hash") != input_hash
        or state.get("policy_hash") != policy_hash
    ):
        raise ValueError("续办状态身份或输入摘要不匹配")
    entries, theses, buys = state["entry_history"], state["holding_theses"], state["buy_events"]
    if not isinstance(entries, list) or not isinstance(theses, dict) or not isinstance(buys, dict):
        raise ValueError("续办状态结构无效")
    by_id, open_codes = {}, set()
    for event in entries:
        identity, code, status = event["event_id"], event["code"], event["status"]
        if (
            not isinstance(identity, str)
            or not identity
            or identity in by_id
            or not MAIN_BOARD.fullmatch(code)
            or status not in {"OPEN", "FILLED", "ENDED"}
            or aware_time(event["trigger_available_at"]) > cutoff
        ):
            raise ValueError("续办事件身份、状态或时点无效")
        session_date(event["period_end"])
        session_date(event["publication_date"])
        if status == "OPEN":
            if code in open_codes:
                raise ValueError("证券存在重复开放事件")
            open_codes.add(code)
        by_id[identity] = event
    for code, thesis in theses.items():
        event = by_id.get(thesis["event_id"])
        if (
            not event
            or event["code"] != code
            or event["status"] != "FILLED"
            or session_date(thesis["entry_session"]) >= target
        ):
            raise ValueError("持仓依据与已成交事件不符")
        exit_target = thesis.get("exit_target")
        if exit_target and (
            exit_target.get("code") != code
            or exit_target.get("event_id") != event["event_id"]
            or aware_time(exit_target.get("available_at")) > cutoff
        ):
            raise ValueError("续办减仓目标不匹配")
    for code, identity in buys.items():
        event = by_id.get(identity)
        if not event or event["code"] != code or event["status"] != "OPEN":
            raise ValueError("买单缺少已开放事件")
    return by_id


def successor(bundle, decision, input_hash):
    """Compute what a later successful freeze may adopt, never update the ledger."""
    context, context_state = bundle["context"], bundle["strategy_four"]
    entries = {row["event_id"]: deepcopy(row) for row in context_state["entry_history"]}
    theses = deepcopy(context_state["holding_theses"])
    for change in decision.calculation["proposed_event_changes"]:
        identity = change["event_id"]
        code = change["code"]
        if change["kind"] == "OPEN_ENTRY":
            if identity in entries:
                raise ValueError("提案重复新建事件")
            entries[identity] = {k: v for k, v in change.items() if k != "kind"}
        elif change["kind"] == "END_ENTRY":
            if identity not in entries or entries[identity]["status"] != "OPEN":
                raise ValueError("提案终止的事件不开放")
            entries[identity].update(status="ENDED", end_reason=change["reason"])
        elif change["kind"] == "SET_EXIT_TARGET":
            if code not in theses or theses[code]["event_id"] != identity:
                raise ValueError("提案减仓目标缺少持仓依据")
            theses[code]["exit_target"] = {k: v for k, v in change.items() if k != "kind"}
    state = {
        "schema_version": 1,
        "account_id": context["account_id"],
        "target_session": context["target_session"],
        "input_hash": input_hash,
        "policy_hash": bundle["policy_hash"],
        "entry_history": sorted(entries.values(), key=lambda e: e["event_id"]),
        "holding_theses": theses,
        "buy_events": {
            r["code"]: r["event_id"] for r in decision.calculation["sizing"] if r["side"] == "BUY"
        },
    }
    _validated_state(
        state,
        account_id=state["account_id"],
        target=state["target_session"],
        input_hash=input_hash,
        policy_hash=state["policy_hash"],
        cutoff=aware_time(context["input_cutoff"]),
    )
    return state


def _evaluate(bundle, expected_hash, *, expected_definition):
    reject_credentials(bundle)
    if policy_digest(bundle) != expected_hash:
        return _state("INVALID_INPUT", "FIXED_INPUT_HASH_MISMATCH")
    saved = bundle["definition"]
    if any(
        saved[k] != expected_definition[k]
        for k in ("strategy_id", "strategy_version", "implementation_hash", "uses_model")
    ):
        return _state("CONFIG_CHANGED", "FIXED_INPUT_IMPLEMENTATION_CHANGED")
    if bundle.get("schema_version") != 1 or bundle.get("scope") != "S4_READ_ONLY_PREVIEW":
        return _state("INVALID_INPUT", "FIXED_INPUT_SCOPE_MISMATCH")
    values = dict(bundle["context"])
    values["task_sessions"] = tuple(values["task_sessions"])
    context = PlanningContext(**values, input_bundle=bundle)
    account, policy = bundle["account_snapshot"], context.policy
    if (
        context.strategy_id != STRATEGY_ID
        or account["strategy_id"] != STRATEGY_ID
        or account["account_id"] != context.account_id
        or account["target_session"] != context.target_session
        or account["state_id"] != bundle["account_state_id"]
        or account["account_revision"] != bundle["account_revision"]
        or policy["strategy_id"] != STRATEGY_ID
        or policy["account_id"] != context.account_id
        or bundle["policy_hash"] != policy_digest(policy)
        or aware_time(account["snapshot_at"]) > aware_time(context.input_cutoff)
        or aware_time(policy["known_at"]) > aware_time(context.input_cutoff)
    ):
        return _state("INVALID_INPUT", "FIXED_INPUT_BINDING_MISMATCH")
    decision = plan(context)
    result = {
        "state": "PREVIEW_READY" if decision.state == "READY" else decision.state,
        "scope": "S4_READ_ONLY_PREVIEW",
        "account_id": context.account_id,
        "target_session": context.target_session,
        "input_hash": expected_hash,
        "decision": to_wire(asdict(decision)),
    }
    if decision.state != "READY":
        result["reasons"] = to_wire(decision.reasons)
        return result
    proposal = normalize_proposal(
        {
            "proposal_id": "s4-preview:"
            + policy_digest({"input_hash": expected_hash, "intents": decision.ordered_intents}),
            "account_id": context.account_id,
            "strategy_id": STRATEGY_ID,
            "strategy_version": saved["strategy_version"],
            "target_session": context.target_session,
            "market_as_of": context.market_as_of,
            "generated_at": context.generated_at,
            "input_cutoff": context.input_cutoff,
            "account_snapshot_id": bundle["account_state_id"],
            "account_revision": bundle["account_revision"],
            "ordered_intents": decision.ordered_intents,
            "no_order_reason": decision.no_order_reason,
            "provenance_mode": "STRATEGY",
            "market_snapshot_ids": bundle["market_snapshot_ids"],
            "data_evidence": bundle["data_evidence"],
        }
    )
    handoff = successor(bundle, decision, expected_hash)
    result["proposal_preview"] = proposal
    result["decision"]["calculation"]["strategy_four_event_state"] = to_wire(handoff)
    return result


def evaluate(bundle, expected_hash):
    """Replay the captured projection, without reading current sources or ledger state."""
    try:
        return _evaluate(bundle, expected_hash, expected_definition=definition())
    except (ValueError, TypeError, KeyError, ArithmeticError, OSError) as exc:
        return _state("INVALID_INPUT", "FIXED_INPUT_INVALID", detail=str(exc))
