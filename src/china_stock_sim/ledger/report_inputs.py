"""Read-only, all-account inputs for recent60 report publication."""

import json
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import time
from pathlib import Path

from china_stock_sim.ledger.backup_links import owned_regular
from china_stock_sim.ledger.decision_evidence import read_business_document
from china_stock_sim.ledger.document_objects import document_layout, file_identity
from china_stock_sim.ledger.kernel import Transaction, digest
from china_stock_sim.ledger.queries import rebalance_views
from china_stock_sim.ledger.schema import check_schema, validate_accounts
from china_stock_sim.ledger.store import readonly_connection

RECENT_SESSIONS = 60


class ReportDeferred(RuntimeError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


@dataclass
class AccountInputs:
    key: str
    delivery: str
    steps: list
    rendered: int
    versions: tuple
    plans: list
    decisions: list
    policy_files: dict


def _selected_steps(tx, days, plans):
    fields = (
        "id",
        "session",
        "target_session",
        "effective_date",
        "plan_id",
        "kind",
        "step",
        "status",
        "reason",
        "step_id",
        "rendered_revision",
    )
    rows = tx.select("job_runs", fields=fields)
    return [
        tx.get("job_runs", row["id"]) if row["kind"] == "NO_PLAN" else row
        for row in rows
        if row["plan_id"] in plans
        or any(row[k] in days for k in ("session", "target_session", "effective_date"))
    ]


def _account_inputs(ledger, tx, day, local, identity, previous):
    rows = tx.select("plans", fields=("id", "target_session", "task_id", "plan_hash"))
    days = {r["target_session"] for r in rows if r["target_session"]}
    days.update(r["session"] for r in tx.select("daily_nav", fields=("session",)) if r["session"])
    days = set(sorted(days, reverse=True)[:RECENT_SESSIONS]) | {day}
    active = {
        r["id"]
        for r in tx.select(
            "rebalance_tasks",
            fields=("id",),
            in_values={"status": ("ACTIVE", "PENDING", "IN_PROGRESS")},
            ranges={"end_session": {"gte": day}},
        )
    }
    ids = {r["id"] for r in rows if r["target_session"] in days or r["task_id"] in active}
    ids.update(
        r["plan_id"]
        for r in tx.select(
            "orders", fields=("plan_id",), in_values={"status": ("PENDING", "WAITING_DATA")}
        )
        if r["plan_id"]
    )
    decisions = [
        r
        for r in tx.select(
            "strategy_decisions", fields=("id", "target_session", "plan_id", "sequence", "document")
        )
        if r["target_session"] in days or r["plan_id"] in ids
    ]
    steps = _selected_steps(tx, days, ids)
    versions = (tx.state["account_revision"], tx.state["report_revision"])
    own_ack = f"published:{versions[1]}"
    delivery = digest(
        [
            s
            for s in steps
            if not (
                s["kind"] == "STEP"
                and s["step"] == "report"
                and s["step_id"] == own_ack
                and s["status"] == "SUCCEEDED"
                and s["rendered_revision"] == versions[1]
            )
        ]
    )
    policies = tx.select(
        "account_policies", fields=("id", "policy_hash", "effective_session", "document")
    )
    files = {}
    for policy in policies:
        try:
            doc = json.loads(policy["document"])
            layout = document_layout(ledger.root, doc["path"], doc["content_hash"])
            read_business_document(ledger.root, doc)
            stamps = {
                d["path"]: d["file_identity"] for d in [layout, *layout["storage_dependencies"]]
            }
            if not files_current(ledger.root, stamps):
                raise ReportDeferred("REPORT_INPUT_CHANGED")
            files.update(stamps)
        except (OSError, ValueError, KeyError, TypeError):
            files["invalid-policy-" + policy["id"]] = None
    start = tx.state.get("simulation_start_session")
    key = digest(
        [
            identity,
            tx.account,
            versions,
            day,
            local.time() >= time(9),
            previous if start and start < day else None,
            policies,
            sorted(files),
            sorted(days),
            len(rows),
            [r for r in rows if r["id"] in ids],
            decisions,
            rebalance_views(tx, local),
            [s for s in steps if s["kind"] == "NO_PLAN"],
        ]
    )
    return AccountInputs(
        key,
        delivery,
        steps,
        tx.state.get("last_rendered_revision", 0),
        versions,
        sorted(ids),
        [r["id"] for r in decisions],
        files,
    )


def files_current(root, files):
    try:
        return all(
            stamp and file_identity(owned_regular(root, path)) == stamp
            for path, stamp in files.items()
        )
    except (ValueError, OSError):
        return False


class ReportInputs:
    """The SQLite change counters are compared only on their originating connections."""

    def __init__(self, ledger, stack):
        self.ledger = ledger
        self.now = ledger._now()
        local = self.now.astimezone(ledger.settings.timezone)
        self.day = local.date().isoformat()
        self.boundary = self.clock_boundary(local)
        self.databases = []
        db = self.observe(stack, ledger.settings.database)
        repository = getattr(ledger.market, "repository", None)
        market = getattr(repository, "path", Path(ledger.root) / "data/state/market.sqlite3")
        self.observe(stack, market)
        db.execute("BEGIN")
        check_schema(db, full=False)
        validate_accounts(db, ledger.settings)
        accounts = [a for (a,) in db.execute("SELECT account_id FROM accounts ORDER BY account_id")]
        self.accounts = {}
        previous = None
        for account in accounts:
            tx = Transaction(db, account, self.now.isoformat())
            start = tx.state.get("simulation_start_session")
            if previous is None and start and start < self.day:
                value = ledger.market.calendar_operation("previous_session", self.day)
                previous = [value.state, value.data]
            self.accounts[account] = _account_inputs(
                ledger, tx, self.day, local, [str(ledger.root), self.databases[0][2][:2]], previous
            )
        db.rollback()

    @staticmethod
    def clock_boundary(local):
        return local.date(), local.time() >= time(9), local.time() >= time(18, 10)

    def observe(self, stack, path):
        conn = stack.enter_context(closing(readonly_connection(path))) if path.is_file() else None
        self.databases.append((path, conn, self.identity(path, conn)))
        return conn

    @staticmethod
    def identity(path, conn):
        if conn is None:
            return ("created",) if path.exists() else ()
        st = path.stat()
        return (st.st_dev, st.st_ino, conn.execute("PRAGMA data_version").fetchone()[0])

    def evidence_units(self, account):
        # Individual SELECTs finish before the caller verifies a potentially large document.
        # The originating connection's change counter is checked again at publication.
        scope = self.accounts[account]
        db = self.databases[0][1]
        tx = Transaction(db, account, self.now.isoformat())
        for table, identifiers in (("strategy_decisions", scope.decisions), ("plans", scope.plans)):
            for identity in identifiers:
                row = tx.get(table, identity)
                if row is None:
                    raise ReportDeferred("REPORT_INPUT_CHANGED")
                yield table, row

    def check(self):
        if self.boundary != self.clock_boundary(
            self.ledger._now().astimezone(self.ledger.settings.timezone)
        ) or any(self.identity(path, conn) != token for path, conn, token in self.databases):
            raise ReportDeferred("REPORT_INPUT_CHANGED")


@contextmanager
def report_inputs(ledger):
    with ExitStack() as stack:
        yield ReportInputs(ledger, stack)
