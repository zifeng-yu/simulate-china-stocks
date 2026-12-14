"""Independently reproduce S4 material and verify its envelope inside ledger writes."""

from china_stock_sim.common.fees import ExecutionSupportError, aware_time
from china_stock_sim.common.plan_validation import _ACCOUNT_VOLATILE
from china_stock_sim.common.strategy_four_execution import StrategyFourPlanValidator, collect_market
from china_stock_sim.common.wire import to_wire
from china_stock_sim.ledger.decision_evidence import read_decision_core
from china_stock_sim.ledger.kernel import LedgerError, canonical
from china_stock_sim.ledger.plan_storage import resolve_plan
from china_stock_sim.ledger.strategy_four_planning import planning_bundle
from china_stock_sim.strategies.strategy_four import SHANGHAI
from china_stock_sim.strategies.strategy_four_contract import _evaluate


def _financial_snapshot(account):
    return {key: value for key, value in account.items() if key not in _ACCOUNT_VOLATILE}


class _PriorPlans:
    """Resolve prior evidence from the same account transaction."""

    def __init__(self, root, tx):
        self.root, self.tx = root, tx

    def get_plan(self, account, *, target_session):
        if account != self.tx.account["account_id"]:
            raise LedgerError("INTEGRITY_ERROR", "策略四跨日账户不一致")
        return resolve_plan(
            self.root, next(iter(self.tx.list("plans", target_session=target_session)), None)
        )

    def get_strategy_decision_binding(self, account, *, decision_id):
        from china_stock_sim.ledger.strategy_decisions import verify_decision_record

        if account != self.tx.account["account_id"]:
            raise LedgerError("INTEGRITY_ERROR", "策略四跨日账户不一致")
        return verify_decision_record(
            self.root, self.tx.get("strategy_decisions", decision_id), materialize=False
        )


def verify_material(service, tx, proposal, core, policy, definition):
    """Check that a caller cannot supply substitute inputs or handoff state."""
    bundle = core["input_bundle"]
    target, cutoff = proposal["target_session"], aware_time(proposal["input_cutoff"])
    recorded = bundle["account_snapshot"]
    snapshot = service._report(tx, target, service._now(), mode="recent")
    if canonical(_financial_snapshot(snapshot["account"])) != canonical(
        _financial_snapshot(recorded)
    ):
        raise LedgerError("STALE_ACCOUNT", "策略四输入的资金、批次或财务修订与账本不符")
    snapshot["account"] = recorded
    try:
        rebuilt = planning_bundle(
            service.settings,
            service.market,
            _PriorPlans(service.root, tx),
            snapshot,
            policy,
            definition,
            target,
            cutoff.astimezone(SHANGHAI),
            generated_at=lambda: aware_time(bundle["context"]["generated_at"]),
        )
    except ExecutionSupportError as exc:
        raise LedgerError(exc.code, exc.message, **exc.details) from exc
    if canonical(rebuilt) != canonical(bundle):
        raise LedgerError("INTEGRITY_ERROR", "策略四固定输入与权威账户或市场事实复算不一致")
    outcome = _evaluate(
        rebuilt, proposal["decision_ref"]["input_hash"], expected_definition=definition
    )
    original = {**proposal, "decision_ref": None}
    if (
        outcome["state"] != "PREVIEW_READY"
        or canonical(outcome["proposal_preview"]) != canonical(original)
        or canonical(outcome["decision"]["calculation"]) != canonical(core["calculation"])
    ):
        raise LedgerError("INTEGRITY_ERROR", "策略四提案或事件交接与规则复算不一致")


def validate_s4_plan(service, proposal, account, rules, core):
    return StrategyFourPlanValidator().validate_plan(
        proposal,
        account,
        collect_market(service.market, proposal),
        rules,
        now=service._now(),
        decision_core=core,
    )


def verify_freeze(service, account, payload, rules):
    """A direct ledger write must match independently reproduced execution evidence."""
    proposal = payload["validation_report"]["source_proposal"]
    core = read_decision_core(service.root, payload["decision_ref"])
    result = validate_s4_plan(service, proposal, account, rules, core)
    if result["status"] != "VALID":
        raise LedgerError(result["status"], "策略四冻结复验未通过", issues=result["issues"])

    def stable(value):
        return {
            key: item
            for key, item in value.items()
            if key != "account_snapshot" and not (key == "task_id" and item is None)
        }

    if canonical(stable(payload)) != canonical(stable(to_wire(result["plan_envelope"]))):
        raise LedgerError("INTEGRITY_ERROR", "策略四冻结载荷与执行复验结果不符")
