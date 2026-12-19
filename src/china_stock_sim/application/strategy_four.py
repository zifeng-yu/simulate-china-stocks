"""Independent, read-only S4 previews and fixed-input replay."""

import sqlite3
from datetime import datetime

from china_stock_sim.application.execution import ExecutionApplication
from china_stock_sim.application.strategy import planning_lock
from china_stock_sim.common.fees import ExecutionSupportError, aware_time, session_date
from china_stock_sim.common.policies import policy_digest
from china_stock_sim.ledger.decision_evidence import read_business_document, verification_scope
from china_stock_sim.ledger.evidence import document
from china_stock_sim.ledger.kernel import LedgerError
from china_stock_sim.ledger.service import LedgerService
from china_stock_sim.ledger.strategy_four_planning import _previous_core, planning_bundle
from china_stock_sim.market.service import MarketDataService
from china_stock_sim.strategies.strategy_four import SHANGHAI, STRATEGY_ID
from china_stock_sim.strategies.strategy_four_contract import _evaluate, _state, definition
from china_stock_sim.strategies.strategy_four_contract import evaluate as evaluate


def _deadline(target):
    return aware_time(target + "T09:00:00+08:00")


def _current_policy(row, expected, account_id, target, cutoff):
    policy = row["policy"]
    return (
        row.get("definition_status") == "REGISTERED"
        and all(
            row["definition"].get(k) == expected[k]
            for k in ("strategy_id", "strategy_version", "implementation_hash", "uses_model")
        )
        and row["policy_hash"] == policy_digest(policy)
        and policy["account_id"] == account_id
        and policy["strategy_id"] == STRATEGY_ID
        and (policy.get("effective_from") is None or policy["effective_from"] <= target)
        and (policy.get("effective_to") is None or target <= policy["effective_to"])
        and aware_time(policy["known_at"]) <= cutoff
    )


class StrategyFourApplication:
    def __init__(self, settings, *, market=None, ledger=None, clock=None):
        self.settings = settings
        self.market = market if market is not None else MarketDataService(settings.root)
        self.clock = clock or (lambda: datetime.now(SHANGHAI))
        self.ledger = ledger if ledger is not None else LedgerService(settings, market=self.market)

    def preview(self, account_id, target_session, *, knowledge_cutoff=None, include_input=False):
        try:
            target = session_date(target_session)
            requested = (
                aware_time(knowledge_cutoff).astimezone(SHANGHAI) if knowledge_cutoff else None
            )
        except ValueError as exc:
            return _state("INVALID_INPUT", "INVALID_TARGET_OR_CUTOFF", detail=str(exc))
        with verification_scope(self.settings.root, persist=False):
            return self._preview(account_id, target, requested, include_input)

    def _preview(self, account_id, target, requested, include_input):
        started = aware_time(self.clock()).astimezone(SHANGHAI)
        if requested and requested > started:
            return _state("INVALID_INPUT", "FUTURE_KNOWLEDGE_CUTOFF")
        try:
            selected_policy = self.ledger.get_account_policy(account_id, target)
            if selected_policy["policy"]["strategy_id"] != STRATEGY_ID:
                return _state("INVALID_INPUT", "ACCOUNT_NOT_S4")
            locator = self.ledger.get_plan_header(account_id, target_session=target)
            if locator:
                plan_record, _, _ = _previous_core(
                    self.ledger, self.settings.root, account_id, locator, started
                )
                return {
                    "state": "FROZEN",
                    "scope": "S4_READ_ONLY_PREVIEW",
                    "account_id": account_id,
                    "target_session": target,
                    "plan_id": plan_record["plan_id"],
                    "plan_hash": plan_record["plan_hash"],
                }
            if started >= _deadline(target):
                return _state("MISSED_CUTOFF", "MISSED_CUTOFF")
            snapshot = self.ledger.report_snapshot(account_id, target, mode="recent")
            account = snapshot["account"]
            if (
                account["strategy_id"] != STRATEGY_ID
                or account["account_id"] != account_id
                or account["target_session"] != target
                or snapshot["target_session"] != target
            ):
                return _state("INVALID_INPUT", "ACCOUNT_TARGET_BINDING_MISMATCH")
            observed = max(aware_time(snapshot["snapshot_at"]), aware_time(account["snapshot_at"]))
            cutoff = requested or observed.astimezone(SHANGHAI)
            if observed > cutoff:
                return _state("WAITING_INPUT", "ACCOUNT_SNAPSHOT_AFTER_CUTOFF")
            if cutoff > aware_time(self.clock()) or cutoff >= _deadline(target):
                return _state("WAITING_INPUT", "ACCOUNT_SNAPSHOT_OUTSIDE_PLANNING_TIME")
            policy_row = snapshot["account_policy"]
            if (
                policy_row.get("policy_hash") != selected_policy["policy_hash"]
                or snapshot["account_revision"] != account["account_revision"]
            ):
                return _state("WAITING_INPUT", "ACCOUNT_CHANGED_RETRY")
            expected = definition()
            if not _current_policy(policy_row, expected, account_id, target, cutoff):
                return _state("CONFIG_CHANGED", "S4_POLICY_NOT_ADOPTED")
            if not account["can_plan"]:
                return {"state": "WAITING_INPUT", "reasons": account["blocking_reasons"]}
            return self._assemble(snapshot, policy_row, expected, target, cutoff, include_input)
        except (ValueError, ArithmeticError, OSError, KeyError, TypeError, sqlite3.Error) as exc:
            return _state("WAITING_INPUT", "ACCOUNT_OR_EVIDENCE_UNAVAILABLE", detail=str(exc))

    def _assemble(self, snapshot, policy_row, expected, target, cutoff, include_input):
        try:
            bundle = planning_bundle(
                self.settings,
                self.market,
                self.ledger,
                snapshot,
                policy_row,
                expected,
                target,
                cutoff,
                generated_at=lambda: aware_time(self.clock()).astimezone(SHANGHAI),
            )
        except ExecutionSupportError as exc:
            return _state(exc.code, exc.message, **exc.details)
        account = snapshot["account"]
        latest = self.ledger.account_state(account["account_id"], target)
        if (
            latest["state_id"] != account["state_id"]
            or latest["account_revision"] != account["account_revision"]
        ):
            return _state("WAITING_INPUT", "ACCOUNT_CHANGED_RETRY")
        result = _evaluate(bundle, policy_digest(bundle), expected_definition=expected)
        if aware_time(self.clock()) >= _deadline(target):
            return _state("MISSED_CUTOFF", "MISSED_CUTOFF")
        if include_input:
            result["input_bundle"] = bundle
        return result

    def publish(self, account_id, target_session, *, execution=None):
        """Explicitly register and freeze a strategy proposal; execution is separate."""
        try:
            target = session_date(target_session)
            policy = self.ledger.get_account_policy(account_id, target)
            if policy["policy"]["strategy_id"] != STRATEGY_ID:
                return _state("INVALID_INPUT", "ACCOUNT_NOT_S4")
            runner = (
                execution
                if execution is not None
                else ExecutionApplication(self.settings, market=self.market, ledger=self.ledger)
            )
            with (
                planning_lock(self.settings.root, account_id, target),
                verification_scope(self.settings.root, persist=True),
            ):
                return self._publish(account_id, target, runner)
        except LedgerError as exc:
            return exc.as_dict()
        except ExecutionSupportError as exc:
            return _state(exc.code, exc.message, **exc.details)
        except (ValueError, ArithmeticError, OSError, KeyError, TypeError, sqlite3.Error) as exc:
            return _state("WAITING_INPUT", "ACCOUNT_OR_EVIDENCE_UNAVAILABLE", detail=str(exc))

    def _publish(self, account_id, target, runner):
        now = aware_time(self.clock())
        locator = self.ledger.get_plan_header(account_id, target_session=target)
        if locator:
            original, _, _ = _previous_core(
                self.ledger, self.settings.root, account_id, locator, now
            )
            return {"state": "FROZEN", "plan_id": original["plan_id"], "replayed": True}
        if now >= _deadline(target):
            return _state("MISSED_CUTOFF", "MISSED_CUTOFF")
        row = self.ledger.get_strategy_decision(account_id, target_session=target)
        refresh = (
            row is None
            or row["state"] == "WAITING_INPUT"
            or (
                row["state"] in {"PREPARED", "PROPOSED"}
                and row["account_revision"]
                != self.ledger.revision_state(account_id)["account_revision"]
            )
        )
        if refresh:
            preview = self.preview(account_id, target, include_input=True)
            if preview["state"] != "PREVIEW_READY":
                return preview
            proposal, bundle = preview["proposal_preview"], preview["input_bundle"]
            prepared = self.ledger.prepare_strategy_decision(
                account_id,
                {
                    "target_session": target,
                    "market_as_of": proposal["market_as_of"],
                    "input_cutoff": proposal["input_cutoff"],
                    "input_bundle": bundle,
                    "input_hash": preview["input_hash"],
                    "expected_sequence": row["sequence"] if row else 0,
                },
                operation_id="s4-prepare:"
                + policy_digest([preview["input_hash"], row["sequence"] if row else 0]),
                expected_revision=bundle["account_revision"],
            )
            if prepared["state"] not in {"APPLIED", "ALREADY_APPLIED"}:
                return prepared
            row = self.ledger.get_strategy_decision(account_id, target_session=target)
        if row["state"] in {"PREPARED", "WAITING_VALIDATION"}:
            bundle, _ = read_business_document(self.settings.root, row["input_document"])
            preview = evaluate(bundle, row["input_hash"])
            if preview["state"] != "PREVIEW_READY":
                return preview
            proposal = preview["proposal_preview"]
            proposal.pop("decision_ref")
            core = {
                "schema_version": 1,
                "decision_id": row["decision_id"],
                "account_policy": bundle["context"]["policy"],
                "strategy_implementation_hash": row["strategy_implementation_hash"],
                "input_bundle": bundle,
                "proposal": proposal,
                "calculation": preview["decision"]["calculation"],
            }
            reference = document(self.settings.root, "strategy", core)
            proposal = {
                **proposal,
                "decision_ref": {
                    "decision_id": row["decision_id"],
                    "account_policy_id": row["policy_id"],
                    "account_policy_hash": row["policy_hash"],
                    "input_hash": row["input_hash"],
                    "strategy_implementation_hash": row["strategy_implementation_hash"],
                    "decision_core": reference,
                },
            }
            saved = self.ledger.save_strategy_decision(
                account_id,
                {
                    "decision_id": row["decision_id"],
                    "target_session": target,
                    "expected_sequence": row["sequence"],
                    "state": "PROPOSED",
                    "proposal": proposal,
                    "decision_core": core,
                },
                operation_id="s4-propose:" + policy_digest([reference, row["sequence"]]),
                expected_revision=row["account_revision"],
            )
            if saved["state"] not in {"APPLIED", "ALREADY_APPLIED"}:
                return saved
            row = self.ledger.get_strategy_decision(account_id, target_session=target)
        if row["state"] == "FROZEN":
            return _state("INTEGRITY_ERROR", "S4_FROZEN_PLAN_MISSING")
        if row["state"] != "PROPOSED":
            return _state(row["state"], "S4_DECISION_UNAVAILABLE")
        result = runner.freeze(
            row["proposal"], operation_id="s4-freeze:" + row["input_hash"], summary=True
        )
        if result["state"] in {"APPLIED", "ALREADY_APPLIED"}:
            return {
                "state": "FROZEN",
                "plan_id": result["plan_id"],
                "decision_id": row["decision_id"],
            }
        return result
