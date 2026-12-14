"""A committed freeze is consumable only after a separate committed read before its deadline."""

import json
from contextlib import closing
from datetime import datetime, time
from zoneinfo import ZoneInfo

from china_stock_sim.ledger.store import readonly_connection
from china_stock_sim.market.contracts import aware_time

PROTOCOL = "INDEPENDENT_COMMITTED_READ_1"


def cutoff(day):
    return datetime.combine(datetime.fromisoformat(day).date(), time(9), ZoneInfo("Asia/Shanghai"))


def pending_error(pending):
    from china_stock_sim.ledger.kernel import LedgerError

    return LedgerError(
        "WAITING_FREEZE_CONFIRMATION",
        "截止前正式提交待权威核对",
        account_id=pending.get("account_id"),
        target_session=pending.get("target_session"),
        plan_id=pending.get("plan_id"),
        operation_id=pending.get("operation_id"),
    )


def require_receipt(db, account, plan_id, header_hash, operation, protocol):
    from china_stock_sim.ledger.kernel import LedgerError, digest

    row = db.execute(
        "SELECT data FROM job_runs WHERE account_id=? AND id=?",
        (account, "freeze-witness:" + plan_id),
    ).fetchone()
    if protocol is None:
        if row is not None or operation is not None:
            raise LedgerError("INTEGRITY_ERROR", "已登记见证的计划缺少对应协议")
        return None
    if protocol != PROTOCOL:
        raise LedgerError("INTEGRITY_ERROR", "冻结见证版本不受支持")
    if row is None:
        raise LedgerError("INTEGRITY_ERROR", "已完成确认的冻结缺少对应见证")
    proof = json.loads(row[0])
    binding = proof.get("binding", {})
    if (
        proof.get("kind") != "FREEZE_WITNESS"
        or proof.get("digest") != digest(binding)
        or binding.get("account_id") != account
        or binding.get("plan_id") != plan_id
        or binding.get("header_hash") != header_hash
        or binding.get("operation_id") != operation
        or not (
            aware_time(binding["authorized_at"])
            <= aware_time(binding["observed_at"])
            < cutoff(binding["target_session"])
        )
    ):
        raise LedgerError("INTEGRITY_ERROR", "冻结提交见证与原计划不一致")
    saved = db.execute(
        "SELECT json_extract(result,'$.commit_id'),json_extract(result,'$.account_revision'),"
        "json_extract(result,'$.plan_id') FROM operations WHERE account_id=? AND operation_id=?",
        (account, operation),
    ).fetchone()
    if not saved or tuple(saved) != (binding["commit_id"], binding["account_revision"], plan_id):
        raise LedgerError("INTEGRITY_ERROR", "冻结见证未匹配原始账本操作")
    return binding


def observe_commit(settings, pending, now):
    """Read formally booked rows, not uncommitted headers or timestamps from the submitting thread."""
    from china_stock_sim.ledger.kernel import LedgerError

    account, plan, operation = (pending[k] for k in ("account_id", "plan_id", "operation_id"))
    with closing(readonly_connection(settings.database)) as independent:
        independent.execute("BEGIN")
        row = independent.execute(
            """SELECT json_extract(p.data,'$.header_hash'),
            json_extract(p.data,'$.document.content_hash'),json_extract(p.data,'$.freeze_operation_id'),
            json_extract(p.data,'$.target_session'),json_extract(p.data,'$.decision_ref.account_policy_hash'),
            json_extract(p.data,'$.frozen_at'),json_extract(p.data,'$.freeze_protocol'),
            json_extract(o.result,'$.commit_id'),json_extract(o.result,'$.account_revision'),
            json_extract(o.result,'$.plan_id'),json_extract(o.result,'$.plan_hash'),json_extract(p.data,'$.plan_hash')
            FROM plans p JOIN operations o ON o.account_id=p.account_id
            WHERE p.account_id=? AND p.id=? AND o.operation_id=?""",
            (account, plan, operation),
        ).fetchone()
        if (
            row is None
            or row[0] != pending["header_hash"]
            or row[2] != operation
            or row[3] != pending["target_session"]
            or row[6] != PROTOCOL
            or not row[7]
            or row[9] != plan
            or row[10] != row[11]
        ):
            raise LedgerError("INTEGRITY_ERROR", "独立读回未匹配冻结原件与权威提交")
        observed = now()
        if observed < aware_time(row[5]) or observed >= cutoff(row[3]):
            raise pending_error(pending)
        return {
            **pending,
            "document_hash": row[1],
            "policy_hash": row[4],
            "authorized_at": row[5],
            "commit_id": row[7],
            "account_revision": row[8],
            "observed_at": observed.isoformat(),
        }


def confirm(db, settings, pending, now):
    """Called under ledger_lock, with no uncommitted change on the writer connection."""
    from china_stock_sim.ledger.kernel import LedgerError, canonical, digest

    binding = observe_commit(settings, pending, now)
    db.execute("BEGIN IMMEDIATE")
    account = pending["account_id"]
    state = json.loads(
        db.execute("SELECT data FROM account_state WHERE account_id=?", (account,)).fetchone()[0]
    )
    if (
        state.get("pending_freeze") != pending
        or state["account_revision"] != binding["account_revision"]
    ):
        raise LedgerError("CONFLICT", "待核冻结与当前账户修订不符")
    proof_id = "freeze-witness:" + binding["plan_id"]
    proof = {
        "kind": "FREEZE_WITNESS",
        "id": proof_id,
        "account_id": account,
        "binding": binding,
        "digest": digest(binding),
    }
    db.execute(
        "INSERT INTO job_runs(id,account_id,data) VALUES(?,?,?)",
        (proof_id, account, canonical(proof)),
    )
    del state["pending_freeze"]
    state["last_processed_at"] = binding["observed_at"]
    db.execute("UPDATE account_state SET data=? WHERE account_id=?", (canonical(state), account))
    db.commit()
    return binding
