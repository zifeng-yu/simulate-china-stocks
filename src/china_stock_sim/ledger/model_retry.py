"""One explicitly authorized restart of an exhausted LLM target, preserving every historical claim."""

from china_stock_sim.ledger.account_policies import _definition, _parameters, _policy_row
from china_stock_sim.ledger.decision_evidence import read_business_document
from china_stock_sim.ledger.evidence import document
from china_stock_sim.ledger.kernel import LedgerError, canonical, digest, identifier
from china_stock_sim.ledger.queries import rebalance_views
from china_stock_sim.ledger.strategy_decisions import decision_identity, verify_decision_record
from china_stock_sim.market.contracts import session_date

LIMIT = 10
FAILED_ATTEMPTS = frozenset({"FAILED", "TIMEOUT", "INVALID", "INTERRUPTED"})


def prior_attempt_binding(row):
    return {
        "attempt_id": row["attempt_id"],
        "attempt_number": row["attempt_number"],
        "row_sha256": digest(row),
        "decision_sequence": row["decision_sequence"],
        "policy_id": row["account_policy_id"],
        "policy_hash": row["account_policy_hash"],
        "input_hash": row["input_hash"],
    }


def verify_authorization(root, stored_grant, *, materialize=True):
    ref = stored_grant["authorization_document"]
    fields = {k: v for k, v in stored_grant.items() if k not in {"authorization_document", "id"}}
    body = read_business_document(root, ref)[0] if materialize else fields
    if (
        digest(fields) != ref["content_hash"]
        or canonical(fields) != canonical(body)
        or body["kind"] != "LLM_RETRY_AUTHORIZATION"
        or stored_grant["id"] != "llm-retry:" + body["target_session"]
        or ref["path"] != f"data/plans/operations/{ref['content_hash']}.json"
        or body["account_id"] != "LLM"
        or body["new_limit"] != LIMIT
        or body["prior_limit"] != 2
        or len(body["prior_attempts"]) != 2
        or [a["attempt_number"] for a in body["prior_attempts"]] != [1, 2]
        or body["prior_policy_id"] == body["new_policy_id"]
        or body["decision_id"] != decision_identity(body["account_id"], body["target_session"])
    ):
        raise LedgerError("INTEGRITY_ERROR", "模型续办授权与不可变原件不符")
    return stored_grant


def resolve_target_policy(root, grant, prior_policy, future_policy, *, materialize=True):
    """Select the immutable target-only policy, explicitly anchored by its ordinary succession."""
    from china_stock_sim.ledger.account_policies import verified_policy

    verify_authorization(root, grant, materialize=materialize)
    selected = grant["target_policy"]
    if (
        prior_policy["policy_id"] != grant["prior_policy_id"]
        or prior_policy["policy_hash"] != grant["prior_policy_hash"]
        or future_policy["policy_id"] != grant["future_policy_id"]
        or future_policy["policy_hash"] != grant["future_policy_hash"]
        or selected["policy_id"] != grant["new_policy_id"]
        or selected["policy_hash"] != grant["new_policy_hash"]
        or selected["effective_session"] != grant["target_session"]
        or future_policy["effective_session"] <= selected["effective_session"]
        or selected["policy_revision"] != prior_policy["policy_revision"] + 1
        or future_policy["policy_revision"] != selected["policy_revision"] + 1
        or selected["policy"]["parameters"] != future_policy["policy"]["parameters"]
        or selected["policy"]["parameters"]
        != {**prior_policy["policy"]["parameters"], "max_attempts_per_target_session": LIMIT}
        or selected["definition"] != future_policy["definition"]
        or selected["definition"]["implementation_hash"] != grant["new_implementation_hash"]
        or any(
            p["policy"]["strategy_id"] != "LLM-Daily"
            or p["policy"]["account_id"] != grant["account_id"]
            for p in (prior_policy, selected, future_policy)
        )
        or selected["policy"]["known_at"] != grant["authorized_at"]
        or future_policy["policy"]["known_at"] != grant["authorized_at"]
    ):
        raise LedgerError("INTEGRITY_ERROR", "本次授权的目标政策、前任或未来普通政策不符")
    if materialize:
        verified_policy(root, prior_policy)
        verified_policy(root, future_policy)
        return verified_policy(root, selected)
    return selected


def verify_prior_attempt(grant, row):
    number = row["attempt_number"]
    if (
        type(number) is not int
        or number not in (1, 2)
        or row["account_id"] != grant["account_id"]
        or row["target_session"] != grant["target_session"]
        or row["decision_id"] != grant["decision_id"]
        or row["status"] not in FAILED_ATTEMPTS
        or canonical(prior_attempt_binding(row)) != canonical(grant["prior_attempts"][number - 1])
        or row["account_policy_id"] != grant["prior_policy_id"]
        or row["account_policy_hash"] != grant["prior_policy_hash"]
    ):
        raise LedgerError("INTEGRITY_ERROR", "续办前模型尝试未绑定原政策、原决策或原件")
    return True


def authorized_prefix(root, tx, target, attempts, policy, prior):
    grant = tx.get("job_runs", "llm-retry:" + target)
    if not grant:
        return None
    verify_authorization(root, grant)
    if (
        prior is None
        or policy["policy_id"] != grant["new_policy_id"]
        or policy["policy_hash"] != grant["new_policy_hash"]
        or prior["decision_id"] != grant["decision_id"]
        or len(attempts) < 2
    ):
        raise LedgerError("INTEGRITY_ERROR", "续办目标、政策或既有调用不符")
    for row in attempts[:2]:
        verify_prior_attempt(grant, row)
    return grant


def authorize(service, account_id, payload, operation_id, expected_revision):
    payload = service._payload(payload)
    keys = {
        "target_session",
        "prior_policy_id",
        "prior_policy_hash",
        "prior_decision_ref",
        "new_implementation_hash",
        "new_limit",
        "reason",
    }
    if (
        set(payload) != keys
        or payload["new_limit"] != LIMIT
        or type(payload["new_limit"]) is not int
    ):
        raise LedgerError(
            "INVALID_INPUT", "续办必须提交目标、原政策和决策原件、指定新实现、总限额10和原因"
        )
    target = session_date(payload["target_session"])
    reason = identifier(payload["reason"], "授权原因")

    def apply(tx):
        service._session(target)
        service._before_cutoff(target)
        if (
            account_id != "LLM"
            or tx.account["strategy_id"] != "LLM-Daily"
            or tx.get("job_runs", "llm-retry:" + target)
        ):
            raise LedgerError("CONFLICT", "每个LLM目标只能显式续办一次")
        prior = service._registered_policy_tx(tx, target)
        latest = max(tx.list("account_policies"), key=lambda p: p["policy_revision"])
        if (
            latest["policy_id"] != prior["policy_id"]
            or payload["prior_policy_id"] != prior["policy_id"]
            or payload["prior_policy_hash"] != prior["policy_hash"]
            or prior["policy"]["parameters"]["max_attempts_per_target_session"] != 2
        ):
            raise LedgerError("CONFLICT", "原政策、最新修订或原限额已改变")
        if (
            any(r["status"] in {"PENDING", "WAITING_DATA"} for r in tx.list("orders"))
            or any(
                r["status"] not in {"COMPLETE", "EXPIRED"}
                for r in rebalance_views(tx, service._now())
            )
            or any(
                r["target_session"] > target
                for table in ("strategy_decisions", "model_attempts", "plans")
                for r in tx.select(table, fields=("target_session",))
            )
            or tx.list("plans", target_session=target)
        ):
            raise LedgerError("CONFLICT", "已有冻结、未决交易、父任务或后续目标占用")
        original = verify_decision_record(
            service.root, tx.get("strategy_decisions", decision_identity(account_id, target))
        )
        absent = tx.get("job_runs", "no-plan:" + target)
        if (
            not original
            or original["state"] != "MODEL_FAILED"
            or original["document"] != payload["prior_decision_ref"]
            or original.get("proposal")
            or original.get("plan_id")
            or original["policy_hash"] != prior["policy_hash"]
            or original["account_revision"] != tx.state["account_revision"]
            or not absent
            or absent.get("kind") != "NO_PLAN"
            or absent.get("status") != "MODEL_FAILED"
        ):
            raise LedgerError(
                "CONFLICT", "仅可续办未冻结、原金融输入仍有效且已登记模型失败的同一决策"
            )
        attempts = sorted(
            tx.list("model_attempts", target_session=target), key=lambda a: a["attempt_number"]
        )
        if [a["attempt_number"] for a in attempts] != [1, 2] or any(
            a["status"] not in FAILED_ATTEMPTS
            or a["decision_id"] != original["decision_id"]
            or a["account_policy_hash"] != prior["policy_hash"]
            or a["input_hash"] != original["input_hash"]
            for a in attempts
        ):
            raise LedgerError("CONFLICT", "既有两次调用尚未确认失败或身份不符")
        for a in attempts:
            for field in ("request", "response"):
                obj = a.get(field + "_document")
                if not obj or obj["content_hash"] != a.get(field + "_hash"):
                    raise LedgerError("INTEGRITY_ERROR", "既有模型调用原件缺失")
                read_business_document(service.root, obj)
        definition, status = _definition(service.settings, tx.account["strategy_id"])
        if (
            status != "REGISTERED"
            or definition["implementation_hash"] != payload["new_implementation_hash"]
        ):
            raise LedgerError("CONFLICT", "已安装的模型策略身份与授权不符")
        parameters = _parameters(
            definition,
            {**prior["policy"]["parameters"], "max_attempts_per_target_session": LIMIT},
            account_id=account_id,
        )
        if {**parameters, "max_attempts_per_target_session": 2} != prior["policy"]["parameters"]:
            raise LedgerError("CONFLICT", "续办授权仅允许改变尝试限额")
        new = _policy_row(
            service.root,
            tx.account,
            definition,
            parameters,
            latest["policy_revision"] + 1,
            target,
            tx.now,
            prior["display_name"],
            reason,
        )
        new.update(account_id=account_id, id=new["policy_id"])
        following = service._adjacent("next_session", target)
        if not following or following <= target:
            raise LedgerError("WAITING_DATA", "下一交易日未知，不能登记普通未来政策")
        future = _policy_row(
            service.root,
            tx.account,
            definition,
            parameters,
            latest["policy_revision"] + 2,
            following,
            tx.now,
            prior["display_name"],
            reason,
        )
        tx.append("account_policies", future["policy_id"], future)
        absence = document(service.root, "operations", absent)
        grant = {
            "kind": "LLM_RETRY_AUTHORIZATION",
            "account_id": account_id,
            "target_session": target,
            "decision_id": original["decision_id"],
            "prior_decision_ref": original["document"],
            "prior_policy_id": prior["policy_id"],
            "prior_policy_hash": prior["policy_hash"],
            "new_policy_id": new["policy_id"],
            "new_policy_hash": new["policy_hash"],
            "prior_limit": 2,
            "new_limit": LIMIT,
            "target_policy": new,
            "future_policy_id": future["policy_id"],
            "future_policy_hash": future["policy_hash"],
            "future_effective_session": following,
            "prior_attempts": [prior_attempt_binding(a) for a in attempts],
            "operation_id": operation_id,
            "authorized_at": tx.now,
            "prior_no_plan_document": absence,
            "new_implementation_hash": definition["implementation_hash"],
            "reason": reason,
        }
        ref = document(service.root, "operations", grant)
        tx.append("job_runs", "llm-retry:" + target, {**grant, "authorization_document": ref})
        tx.save(
            "job_runs",
            "no-plan:" + target,
            {
                "kind": "SUPERSEDED_NO_PLAN",
                "target_session": target,
                "status": "RETRY_AUTHORIZED",
                "authorization_document": ref,
                "prior_no_plan_document": absence,
                "processed_at": tx.now,
            },
        )
        return {
            "policy_id": new["policy_id"],
            "policy_hash": new["policy_hash"],
            "policy_revision": new["policy_revision"],
            "future_effective_session": following,
            "future_policy_id": future["policy_id"],
            "future_policy_hash": future["policy_hash"],
            "target_session": target,
            "authorization_document": ref,
            "attempts_used": len(attempts),
            "total_attempt_limit": LIMIT,
        }

    return service._mutate(
        account_id,
        operation_id,
        {"action": "authorize_model_retry", **payload},
        expected_revision,
        target,
        apply,
        financial=False,
        before_commit_target=target,
    )


def pending_retry_projection(root, db, account, target, now):
    """Read only one target in the caller's existing SQLite snapshot. An unproved grant is never ready."""
    import json
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from china_stock_sim.market.contracts import aware_time

    def indexed(table, identity):
        entry = db.execute(
            f"SELECT data FROM {table} WHERE account_id=? AND id=?", (account, identity)
        ).fetchone()
        return {**json.loads(entry[0]), "id": identity, "account_id": account} if entry else None

    grant = indexed("job_runs", "llm-retry:" + target)
    if not grant:
        return None
    instant = aware_time(now) if isinstance(now, str) else now
    cutoff = datetime.fromisoformat(target + "T09:00:00").replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    if instant >= cutoff or instant < aware_time(grant["authorized_at"]):
        return None
    prior = indexed("account_policies", grant["prior_policy_id"])
    future = indexed("account_policies", grant["future_policy_id"])
    decision = indexed("strategy_decisions", grant["decision_id"])
    absence = indexed("job_runs", "no-plan:" + target)
    if (
        not prior
        or not future
        or not decision
        or not absence
        or decision["state"] != "MODEL_FAILED"
        or decision["document"] != grant["prior_decision_ref"]
        or absence.get("kind") != "SUPERSEDED_NO_PLAN"
        or absence.get("authorization_document") != grant["authorization_document"]
    ):
        return None
    resolve_target_policy(root, grant, prior, future)
    # This state lasts only until the ordinary planner records its new preparation.
    # An unexpected additional claim must never cause the prior failed decision to advertise a retry.
    attempts = db.execute(
        "SELECT id,data FROM model_attempts WHERE account_id=? "
        "AND json_extract(data,'$.target_session')=? ORDER BY rowid LIMIT 3",
        (account, target),
    ).fetchall()
    if len(attempts) != 2:
        return None
    for identity, data in attempts:
        verify_prior_attempt(grant, {**json.loads(data), "id": identity, "account_id": account})
    if db.execute(
        "SELECT 1 FROM plans WHERE account_id=? AND json_extract(data,'$.target_session')=?",
        (account, target),
    ).fetchone():
        return None
    return {
        "state": "RETRY_AUTHORIZED",
        "attempts_used": len(attempts),
        "total_attempt_limit": LIMIT,
        "target_session": target,
        "authorized_at": grant["authorized_at"],
        "cutoff": cutoff.isoformat(),
    }
