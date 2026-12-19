"""Bounded, replaceable display checkpoints. Only the ledger verifies financial evidence."""

import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from inspect import getsource
from pathlib import Path
from time import monotonic

from china_stock_sim.ledger import decision_evidence, validator_release
from china_stock_sim.ledger.backup_links import owned_regular
from china_stock_sim.ledger.kernel import _WRITE_DEADLINE, LedgerError, digest
from china_stock_sim.ledger.report_inputs import ReportDeferred, files_current
from china_stock_sim.ledger.strategy_decisions import verify_decision_record
from china_stock_sim.market.storage import atomic_text
from china_stock_sim.market.storage import digest as checksum
from china_stock_sim.reporting.audit import (
    _plan_audit,
    _summary_identity,
    _validated_proof,
    account_filename,
)
from china_stock_sim.reporting.proof_reuse import ReportProofReuse
from china_stock_sim.reporting.trading_data import _FILL_FIELDS, _ORDER_FIELDS
from china_stock_sim.reporting.trading_history import projection
from china_stock_sim.runtime.recording import stage

DIRECTORY = Path("data/state/report-checkpoints")
HEADER_LIMIT = 256 * 1024
PAYLOAD_LIMIT = 16 * 1024 * 1024
AUDIT_LIMIT = 32 * 1024 * 1024


def code_identity():
    package = Path(__file__).resolve().parents[1]
    sources = sorted((package / "reporting").glob("*.py")) + [
        package / "common/model_status.py",
        package / "ledger/model_planning_view.py",
        package / "runtime/net_display.py",
        package / "runtime/net_time.py",
        package / "ledger/report_inputs.py",
        package / "ledger/trading_history.py",
    ]
    signatures = tuple((p, p.stat().st_mtime_ns, p.stat().st_ctime_ns) for p in sources)
    return _source_hashes(package, signatures, decision_evidence.verification_identity())


@lru_cache(maxsize=1)
def _source_hashes(package, signatures, validator):
    from china_stock_sim.reporting import ledger as publisher

    accounting = (
        "ledger/report_inputs.py",
        "ledger/trading_history.py",
        "reporting/account_cache.py",
        "reporting/proof_reuse.py",
        "reporting/audit.py",
        "reporting/strategy_four.py",
        "reporting/trading_history.py",
        "reporting/trading_data.py",
    )

    def source(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    cache_version = checksum(
        [
            validator,
            *[source(package / name) for name in accounting],
            *[
                getsource(f)
                for f in (
                    publisher.homepage_account,
                    publisher.homepage_statements,
                    publisher.homepage_orders,
                    publisher.homepage_execution,
                    publisher._account_report,
                )
            ],
        ]
    )
    display_version = checksum([source(p) for p, _, _ in signatures])
    # Only the reviewed account projection may retain its predecessor. The
    # display identity, account inputs, policy files and dependency proofs
    # are still checked independently.
    return validator_release.COMPATIBLE_ACCOUNT_CACHE.get(cache_version, cache_version), display_version


_PROOF_REUSE = ContextVar("report_proof_reuse", default=None)
_PROGRESS = ContextVar("report_slice_progress", default=None)


@contextmanager
def slice_progress():
    progress = []
    token = _PROGRESS.set(progress)
    repair = _PROOF_REUSE.set(ReportProofReuse())
    try:
        yield
    finally:
        _PROOF_REUSE.reset(repair)
        _PROGRESS.reset(token)


def completed_unit(identity):
    progress = _PROGRESS.get()
    if progress is not None:
        progress[:] = [identity]


def budget(deadline=None):
    deadline = _WRITE_DEADLINE.get() if deadline is None else deadline
    if deadline is not None and monotonic() >= deadline:
        error = ReportDeferred("REPORT_BUDGET_EXHAUSTED")
        progress = _PROGRESS.get()
        error.progress_key = progress[-1] if progress else None
        raise error
    return deadline


def warm_units(ledger, account, inputs, deadline):
    if budget(deadline) is None:
        return
    for table, row in inputs.evidence_units(account):
        limit = budget(deadline)

        if table == "plans":
            kind, key = "public_plan_summary", _summary_identity(row, account)
        else:
            kind, key = "strategy_decision", digest(row)
        if key is not None and _writer_proof(ledger.root, kind, key, deadline, persistent_only=True):
            continue

        def verify():
            start = monotonic()
            if table == "plans":
                _plan_audit(ledger.root, row, account, materialize=False)
            else:
                try:
                    verify_decision_record(ledger.root, row, materialize=False)
                except LedgerError:
                    pass  # The full snapshot preserves the original diagnostic.
            if key is not None:
                if durable_proof(ledger.root, kind, key):
                    completed_unit(key)
            end = monotonic()
            return {
                "active_ms": round((end - start) * 1000),
                "overrun_ms": max(0, round((end - limit) * 1000)),
            }

        stage(
            "report.verify_plan" if table == "plans" else "report.verify_decision",
            verify,
            account_id=account,
        )


def on_disk(root, name):
    return owned_regular(root, DIRECTORY / name)


def bounded(path, limit):
    if not path.is_file() or path.stat().st_size > limit:
        raise ValueError("REPORT_CHECKPOINT_SIZE")
    with path.open("rb") as stream:
        value = stream.read(limit + 1)
    if len(value) > limit:
        raise ValueError("REPORT_CHECKPOINT_SIZE")
    return value


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def receipt(root, name):
    body = json.loads(bounded(on_disk(root, name), HEADER_LIMIT))
    if checksum(body["data"]) != body["sha256"]:
        raise ValueError("REPORT_CHECKPOINT_DIGEST")
    return body["data"]


def save_receipt(root, name, value):
    body = encode({"data": value, "sha256": checksum(value)})
    if len(body.encode()) > HEADER_LIMIT:
        return False
    atomic_text(on_disk(root, name), body)
    return True


def _writer_proof(root, kind, key, deadline, *, persistent_only=False):
    if decision_evidence.cached_validation(root, kind, key, persistent_only=persistent_only):
        return True
    reuse = _PROOF_REUSE.get()
    if reuse is None or not reuse.recover(root, kind, key, deadline):
        return False
    completed_unit(key)
    return True


def proof_current(root, inputs, header, *, repair=False, deadline=None):
    def current(kind, key):
        if repair:
            return _writer_proof(root, kind, key, deadline)
        return decision_evidence.cached_validation(root, kind, key)

    return (
        len(header["plans"]) == len(inputs.plans)
        and len(header["decisions"]) == len(inputs.decisions)
        and files_current(root, inputs.policy_files)
        and all(
            current("public_plan_summary", key)
            for key in header["plans"]
        )
        and all(
            current("strategy_decision", key)
            for key in header["decisions"]
        )
    )


def durable_proof(root, kind, key):
    if decision_evidence.cached_validation(root, kind, key, persistent_only=True):
        return True
    proof = _validated_proof(root, kind, key)
    if not proof or not proof.get("dependencies"):
        return False
    # Carry forward the verified stamps. The validator rechecks those same
    # identities before it promotes an in-memory proof to a durable receipt.
    decision_evidence.remember_validation(
        root, kind, key, proof["dependencies"], details=proof.get("details")
    )
    return decision_evidence.cached_validation(root, kind, key, persistent_only=True)


def durable_proofs(root, head):
    return all(
        durable_proof(root, kind, key)
        for kind, keys in (
            ("public_plan_summary", head["plans"]),
            ("strategy_decision", head["decisions"]),
        )
        for key in keys
    )


_CAPTURE = ContextVar("archived_report_capture", default="")


@contextmanager
def captured_headers(backup_id):
    token = _CAPTURE.set(backup_id)
    try:
        yield
    finally:
        _CAPTURE.reset(token)


def header_name(account):
    identity = _CAPTURE.get() + account
    return hashlib.sha256(identity.encode()).hexdigest() + ".json"


def audit_path(root, account, audit_id):
    if len(audit_id) != 24 or any(c not in "0123456789abcdef" for c in audit_id):
        raise ValueError("REPORT_AUDIT_ID")
    return owned_regular(
        root, Path("reports/strategies") / audit_id / (account_filename(account) + "-audit.json")
    )


def public_audit(root, account, header):
    path = audit_path(root, account, header["audit_id"])
    data = bounded(path, AUDIT_LIMIT)
    html = owned_regular(root, path.with_suffix(".html").relative_to(root))
    if (
        hashlib.sha256(data).hexdigest() != header["audit_json"]
        or file_hash(html) != header["audit_html"]
    ):
        raise ValueError("REPORT_AUDIT_DIGEST")
    return json.loads(data), path


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def lookup(root, account, inputs, version, *, deadline=None):
    try:
        name = header_name(account)
        head = receipt(root, name)
        if head["key"] != inputs.key:
            return None, "INPUT_AND_VALIDATOR_CHANGED" if head["version"] != version else "INPUT_CHANGED"
        if head["version"] != version:
            return None, "VALIDATOR_CHANGED"
        if not proof_current(root, inputs, head, repair=True, deadline=deadline):
            return None, "EVIDENCE_CHANGED"
        body = bounded(on_disk(root, name + ".payload"), PAYLOAD_LIMIT)
        if hashlib.sha256(body).hexdigest() != head["payload"]:
            return None, "PAYLOAD_CHANGED"
        audit, path = public_audit(root, account, head)
        return (json.loads(body), audit, path, head), "CACHE_HIT"
    except (ValueError, OSError, KeyError, TypeError):
        return None, "CHECKPOINT_UNAVAILABLE"


def narrow(row, keys):
    return {key: row[key] for key in keys if key in row}


def display_projection(report):
    view = narrow(
        report,
        (
            "account",
            "account_revision",
            "report_revision",
            "snapshot_at",
            "statements",
            "report_scope",
            "trading_history_projection",
            "cash_entries",
            "cases",
            "tax_items",
            "entitlements",
            "lots",
            "target_session",
        ),
    )
    view["plans"] = [
        narrow(p, ("plan_id", "id", "market_as_of", "target_session", "frozen_at"))
        for p in report["plans"]
    ]
    view["orders"] = []
    for order in report["orders"]:
        row = narrow(order, _ORDER_FIELDS)
        for key in ("result", "last_attempt"):
            if isinstance(order.get(key), dict):
                row[key] = narrow(order[key], ("reason_code", "reason"))
        view["orders"].append(row)
    view["fills"] = [narrow(row, _FILL_FIELDS) for row in report["fills"]]
    return view


def checkpoint(root, account, inputs, version, report, audit, path):
    if (
        audit["state"] != "COMPLETE"
        or projection(report) is None
        or any(
            row.get("state") == "AUDIT_UNAVAILABLE"
            for row in [
                report["account_policy"],
                *report["account_policies"],
                *report["strategy_decisions"],
            ]
        )
    ):
        return None
    head = {
        "key": inputs.key,
        "version": version,
        "sampled_at": report["snapshot_at"],
        "plans": [_summary_identity(row, account) for row in report["plans"]],
        "decisions": [digest(row) for row in report["strategy_decisions"]],
    }
    if (
        not all(head["plans"])
        or not files_current(root, inputs.policy_files)
        or not durable_proofs(root, head)
    ):
        return None
    value = encode(display_projection(report))
    size = len(value.encode())
    if size > PAYLOAD_LIMIT or path.stat().st_size > AUDIT_LIMIT:
        return None
    head.update(
        payload=hashlib.sha256(value.encode()).hexdigest(),
        payload_bytes=size,
        audit_id=path.parent.name,
        audit_json=file_hash(path),
        audit_html=file_hash(path.with_suffix(".html")),
    )
    name = header_name(account)
    atomic_text(on_disk(root, name + ".payload"), value)
    completed_unit(head["payload"])
    return head if save_receipt(root, name, head) else None
