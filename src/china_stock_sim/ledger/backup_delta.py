"""Disposable cross-capture work index. Never a receipt for a new archive."""

import hashlib
import json
import sqlite3
from contextlib import closing

from . import backup_verification as verification
from .backup_links import owned_regular
from .document_objects import file_identity
from .kernel import digest

_NAME = "daily-validated-inputs"
_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RecursionError,
    sqlite3.Error,
    verification.ProgressUnavailable,
)


def _inputs(db):
    """Hash SQL inputs of each original and decision/plan binding separately.

    Policy transitions, retry grants and model attempts always run through the
    full relationship checks. Never share a grant-dependent decision binding.
    """
    policies = {}
    for account, identity, data in db.execute(
        "SELECT account_id,id,data FROM account_policies ORDER BY rowid"
    ):
        policies.setdefault(account, []).append(
            (
                json.loads(data)["effective_session"],
                identity,
                hashlib.sha256(data.encode()).hexdigest(),
            )
        )
    grants = {
        (a, k)
        for a, k in db.execute("SELECT account_id,id FROM job_runs WHERE id GLOB 'llm-retry:*'")
    }

    def linked(table, account, identity):
        row = db.execute(
            f"SELECT data FROM {table} WHERE account_id=? AND id=?", (account, identity)
        ).fetchone()
        return hashlib.sha256(row[0].encode()).hexdigest() if row else None

    fingerprints = {}
    for a, key, data in db.execute("SELECT account_id,id,data FROM strategy_decisions"):
        record = json.loads(data)
        target = record["target_session"]
        raw = hashlib.sha256(data.encode()).hexdigest()

        def token(kind):
            return kind + ":" + digest([kind, "strategy_decisions", a, key])

        fingerprints[token("original")] = raw
        if (a, "llm-retry:" + target) in grants or record.get("retry_authorization_document"):
            continue
        effective = [p for p in policies.get(a, []) if p[0] is None or p[0] <= target]
        plan = linked("plans", a, record.get("plan_id"))
        attempts = [
            linked("model_attempts", a, item) for item in record.get("model_attempt_ids", [])
        ]
        fingerprints[token("binding")] = digest([raw, effective, plan, attempts])
    return fingerprints


def _read(progress):
    raw = verification._read_progress(progress.root, _NAME)
    if not raw:
        return None
    value = verification._checkpoint_data(verification._progress_path(progress.root, _NAME), raw)
    verification._bounded(value)
    if value["root"] != str(progress.root) or value["schema"] != 1:
        return None
    verification._progress_shape(value)
    return value


def _extend_graph(progress, db, base):
    """Extend only a proven prefix or unchanged reference graph, never a deletion."""
    state = base.get("closure")
    if not state or base["rules"]["closure"] != progress.data["binding"]["rules"]["closure"]:
        return
    old_path = owned_regular(progress.root, base["database"])
    if file_identity(old_path) != base["database_stamp"] or not verification._capture_guard(
        old_path
    ):
        return
    tables = verification.tables_for_version(db.execute("PRAGMA user_version").fetchone()[0])
    if state["table_index"] != len(tables) or state["rowid"] is not None:
        return
    guards = {}
    for path, item in state["files"].items():
        if file_identity(owned_regular(progress.root, path)) != item["file_identity"]:
            return
        guards[path] = item["file_identity"]
    prior = {(table, rowid): sha for table, rowid, sha in state["rows"]}
    if len(prior) != len(state["rows"]):
        return
    state = verification._restore_closure(state)
    rows, reused = [], 0
    with closing(verification.readonly_connection(old_path)) as old:
        old.execute("BEGIN")
        for table in tables:
            for rowid, data in db.execute(f"SELECT rowid,data FROM {table} ORDER BY rowid"):
                sha = hashlib.sha256(data.encode()).hexdigest()
                expected = prior.pop((table, rowid), None)
                rows.append([table, rowid, sha])
                if expected == sha:
                    reused += 1
                    continue
                if expected is not None:
                    previous = old.execute(
                        f"SELECT data FROM {table} WHERE rowid=?", (rowid,)
                    ).fetchone()
                    if not previous or hashlib.sha256(previous[0].encode()).hexdigest() != expected:
                        return
                    # Replacing an edge may orphan a dependency. Rebuild rather
                    # than assuming an old over-inclusive graph is equivalent.
                    before = verification._projection(json.loads(previous[0]))
                    if any(before) and before != verification._projection(json.loads(data)):
                        return
                verification._merge_projection(state, verification._projection(json.loads(data)))
    if prior or file_identity(old_path) != base["database_stamp"]:
        return
    state["rows"] = rows
    progress.data["closure"] = state
    progress.data["guards"].update(guards)
    progress.changed_dependencies["daily_rows_reused"] = reused


def prepare(progress, db):
    """Only import positive work after matching both relational and physical inputs."""
    if db.execute("PRAGMA user_version").fetchone()[0] < 3:
        return
    try:
        base = _read(progress)
        if not base:
            return
        rules = progress.data["binding"]["rules"]
        # Even across releases the old ID groups can suggest a partition,
        # never a verification. A resumed capture may now have a newer seed.
        exports = {k: v for k, v in base["results"].items() if k.startswith("export:")}
        epoch = base.get("market_epoch") if base["rules"]["export"] == rules["export"] else None
        progress.market_seed = (epoch, exports)
        if progress.resumed and progress.invalidation != "BACKUP_DEPENDENCIES_RECHECKING":
            return
        inputs = _inputs(db)
        guards, keep, checked = {}, {}, {}
        for key, value in base["results"].items():
            phase = key.partition(":")[0]
            if (
                phase not in ("binding", "original")
                or key in progress.data["results"]
                or rules[phase] != base["rules"][phase]
                or not inputs.get(key)
                or inputs[key] != base["inputs"].get(key)
                or not isinstance(value, dict)
                or not value["paths"]
            ):
                continue
            for name in value["paths"]:
                if name not in checked:
                    checked[name] = file_identity(owned_regular(progress.root, name))
                if (
                    checked[name] != base["guards"][name]
                    or progress.data["guards"].get(name, checked[name]) != checked[name]
                ):
                    break
            else:
                keep[key] = value
                guards.update((name, checked[name]) for name in value["paths"])
        progress.data["guards"].update(guards)
        progress.data["results"].update(keep)
        progress.data["completed_units"] += len(keep)
        progress.changed_dependencies["daily_units_reused"] = len(keep)
        if not progress.resumed:
            _extend_graph(progress, db, base)
    except _ERRORS:
        return  # A missing/corrupt hint never supplies a successful unit.


def publish(progress, db):
    """Only a completed seal may replace the seed. No DB bodies or mutable objects."""
    try:
        inputs = _inputs(db)
        results = {
            key: value
            for key, value in progress.data["results"].items()
            if key in inputs and isinstance(value, dict) and value.get("paths")
        }
        if not results and not progress.data["closure"]:
            return
        guards = {
            path: progress.data["guards"][path]
            for value in results.values()
            for path in value["paths"]
        }
        value = {
            "schema": 1,
            "root": str(progress.root),
            "rules": progress.data["binding"]["rules"],
            "inputs": inputs,
            "results": results,
            "guards": guards,
            "closure": None,
        }
        if progress.data.get("market_epoch"):
            value["market_epoch"] = progress.data["market_epoch"]
            results.update(
                {
                    k: v
                    for k, v in progress.data["results"].items()
                    if k.startswith("export:") and v.get("state") == "READY"
                }
            )
        if progress.data["closure"]:
            path = "data/backups/ledger/" + progress.data["binding"]["archive"] + "/ledger.sqlite3"
            stamp = file_identity(owned_regular(progress.root, path))
            if stamp != progress.database_stamp:
                return
            # Set-valued closure fields are canonicalized by the checkpoint writer.
            value.update(database=path, database_stamp=stamp, closure=progress.data["closure"])
            guards.update(
                {
                    path: stamp,
                    **{
                        name: item["file_identity"]
                        for name, item in value["closure"]["files"].items()
                    },
                }
            )
        verification._write_checkpoint(
            verification._progress_path(progress.root, _NAME),
            value,
            lambda: progress._check_guards(guards),
        )
    except _ERRORS:
        return


def observation_batches(progress, observations, limit):
    """Keep intact direct-observation groups; never import IDs from an old manifest.

    A new ID near the start of the sorted input would otherwise shift every
    subsequent batch. Give the capture's own completed units precedence over
    a newer daily seed. Reserve at most one partial batch for the sorted tail.
    Snapshots can introduce indirect IDs and use the ordinary grouping instead.
    """
    pending = set(observations)
    groups = []
    seed = getattr(progress, "market_seed", (None, {}))[1]
    for results in (progress.data["results"], seed):
        for key, result in results.items():
            if not key.startswith("export:") or result["snapshot_ids"]:
                continue
            ids = result["observation_ids"]
            if (
                len(ids) == limit
                and len(set(ids)) == limit
                and pending.issuperset(ids)
                and key == "export:" + digest([[], ids])
            ):
                groups.append(ids)
                pending.difference_update(ids)
    tail = sorted(pending)
    groups.extend(tail[i : i + limit] for i in range(0, len(tail), limit))
    return groups


def begin_exports(progress, market):
    """Only the real repository can attest its DB, WAL and rollback state."""
    from china_stock_sim.market.evidence import _index_stamp
    from china_stock_sim.market.service import MarketDataService

    if type(market) is not MarketDataService:
        return None
    stamp = _index_stamp(market.repository.path)
    epoch = digest(stamp) if stamp else None
    # An old capture-local export still proves its historical input. It
    # cannot seed a new capture if the market DB changed across slices.
    if progress.data.setdefault("market_epoch", epoch) != epoch:
        progress.data["market_epoch"] = None
    return epoch


def export(progress, market, batch, observed, action):
    key = "export:" + digest([batch, observed])

    def checked():
        epoch = progress.data.get("market_epoch")
        seed = getattr(progress, "market_seed", None)
        if epoch and seed and seed[0] == epoch and key in seed[1]:
            saved = seed[1][key]
            if (
                saved.get("snapshot_ids") == batch
                and (
                    set(observed) <= set(saved["observation_ids"])
                    if batch
                    else observed == saved["observation_ids"]
                )
                and saved.get("index_required")
                == {
                    "path": "data/state/market.sqlite3",
                    "observation_ids": saved["observation_ids"],
                }
                and begin_exports(progress, market) == epoch
            ):
                # The new seal still verifies every source and destination
                # SHA, even when the index expansion itself can be shared.
                stats = progress.changed_dependencies
                stats["daily_exports_reused"] = stats.get("daily_exports_reused", 0) + 1
                return saved
        return action()

    return progress.unit(key, checked)
