"""Account-local certificates for scheduling work on a captured archive."""

import hashlib
from datetime import timedelta
from functools import lru_cache
from pathlib import Path

from china_stock_sim.common.policies import policy_digest
from china_stock_sim.ledger import validator_release
from china_stock_sim.market.contracts import aware_time
from china_stock_sim.scheduler.planning import business_boundaries


@lru_cache(maxsize=1)
def _scheduler_sources(stamps):
    return [hashlib.sha256(path.read_bytes()).hexdigest() for path, *_ in stamps]


def scheduling_identity(financial_rules):
    folder = Path(__file__).parent
    files = (folder / name for name in ("workflow.py", "workflow_due.py", "archive_finance.py"))
    stamps = []
    for path in files:
        info = path.stat()
        stamps.append((path, info.st_mtime_ns, info.st_ctime_ns))
    identity = policy_digest([financial_rules, _scheduler_sources(tuple(stamps))])
    return (validator_release.PRIOR_VALIDATOR if identity == validator_release.EQUIVALENT_SCHEDULER else identity)


def boundary(now, schedule):
    return [now.date().isoformat(), *(now.time() >= clock for clock in business_boundaries(schedule))]


def certificate(app, account, day, target, revision, market, now):
    db = app.settings.database.stat()
    token = market["cursor"]
    # A replaced database, new watermark, revised account, or a new business
    # boundary requires fresh authority. The cursor's sampling clock is not a write.
    return policy_digest(
        [
            day,
            target,
            account,
            boundary(now, app.settings.raw["schedule"]),
            revision,
            db.st_dev,
            db.st_ino,
            market["db"],
            market["wal"],
            market["validator"],
            token["generation"],
            token["identity"],
            token["sequence"],
            app.settings.raw["schedule"],
        ]
    )


def fresh(app, row, key, now, account, target):
    if not isinstance(row, dict) or row.get("key") != key:
        return False
    try:
        if row.get("state") == "FROZEN":
            plan = app.ledger.get_plan_header(account, target_session=target)
            if not plan or not row.get("plan_id") or plan["plan_id"] != row["plan_id"]:
                return False
        elif row.get("state") == "MISSED_CUTOFF":
            if (
                now < aware_time(target + "T09:00:00+08:00")
                or app.ledger.get_plan_header(account, target_session=target)
                or (app.ledger.no_plan_status(account, target) or {}).get("reason")
                != "MISSED_CUTOFF"
            ):
                return False
        else:
            return False
        return (
            timedelta(0) <= now - aware_time(row["confirmed_at"]) < timedelta(minutes=30)
            and app.market.statement_changes(row["cursor"], knowledge_cutoff=now.isoformat())[
                "changes"
            ]
            == []
        )
    except (KeyError, TypeError, ValueError, OSError):
        return False
