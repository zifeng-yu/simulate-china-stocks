"""Small current-target state for the three read-only surfaces."""
import sqlite3

from china_stock_sim.common.fees import aware_time
from china_stock_sim.ledger.model_retry import pending_retry_projection
from china_stock_sim.ledger.strategy_decisions import decision_identity


def read_model_planning(root, db, account, target, now):
    """Use one already-open ledger snapshot; never authorize or claim an attempt."""
    row = db.execute("""SELECT json_extract(data,'$.state'),json_extract(data,'$.updated_at'),
                     json_extract(data,'$.policy_id'),json_extract(data,'$.policy_hash'),
                     json_extract(data,'$.target_session') FROM strategy_decisions
                     WHERE account_id=? AND id=?""", (account, decision_identity(account, target))).fetchone()
    if not row or row[4] != target or row[0] not in {'MODEL_FAILED','PREPARED','WAITING_VALIDATION','PROPOSED'}:
        return None
    if aware_time(row[1]) > aware_time(now):
        return None
    if row[0] == 'MODEL_FAILED':
        grant = pending_retry_projection(root, db, account, target, now)
        if grant is not None:
            return grant
    used = db.execute("""SELECT COUNT(*) FROM model_attempts WHERE account_id=?
        AND json_extract(data,'$.target_session')=?""", (account, target)).fetchone()[0]
    policy = db.execute("""SELECT json_extract(data,'$.policy.parameters.max_attempts_per_target_session')
        FROM account_policies WHERE account_id=? AND id=? AND json_extract(data,'$.policy_hash')=?""",
        (account, row[2], row[3])).fetchone()
    if not policy:
        policy = db.execute("""SELECT json_extract(data,'$.new_limit') FROM job_runs WHERE account_id=? AND id=?
            AND json_extract(data,'$.new_policy_id')=? AND json_extract(data,'$.new_policy_hash')=?""",
            (account, 'llm-retry:'+target, row[2], row[3])).fetchone()
    limit = policy[0] if policy and type(policy[0]) is int and policy[0] >= used else None
    return {'state': row[0], 'attempts_used': used, 'total_attempt_limit': limit, 'target_session': target}


def checked_model_planning(root, db, account, target, now):
    try:
        return read_model_planning(root, db, account, target, now)
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error):
        return {'state': 'MODEL_EVIDENCE_UNKNOWN', 'target_session': target}
