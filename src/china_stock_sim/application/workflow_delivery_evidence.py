"""Read-only evidence for a specific evening. Native readiness is issued by the native observer."""

import hashlib
import json
import os
import re
import sqlite3
import stat
from datetime import datetime
from zoneinfo import ZoneInfo

from china_stock_sim.common import validator_sources
from china_stock_sim.common.policies import policy_digest
from china_stock_sim.common.strategy_four_runtime import options
from china_stock_sim.ledger import LedgerService
from china_stock_sim.ledger.backup_links import identity as file_guard
from china_stock_sim.ledger.backup_links import owned_regular
from china_stock_sim.ledger.monitoring import read_runtime_facts
from china_stock_sim.scheduler.state import WorkflowJournal

ZONE = ZoneInfo("Asia/Shanghai")
BACKUP = re.compile(r"daily-workflow-[0-9a-f]{64}\Z")


def _hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _checked_at(raw, now):
    t = datetime.fromisoformat(raw)
    if t.tzinfo is None or t > now:
        raise ValueError("invalid evidence time")
    return t


def _capture_id(day, versions):
    task = "backup:" + day + ":" + policy_digest(versions)
    return "daily-workflow-" + policy_digest({"task": task, "replaces": None})


def shutdown_dependency_paths(root, manifest_path, report, captured):
    """Enumerate the same verified file identities for the cheap independent native check."""
    paths = {name: owned_regular(root, name) for name in report["files"]}
    paths[str(manifest_path.relative_to(root))] = manifest_path
    absent_flags = []
    for identity in sorted(captured):
        if not BACKUP.fullmatch(identity):
            raise ValueError("invalid automatic capture identity")
        base = owned_regular(root, "data/backups/ledger/" + identity)
        capture = owned_regular(base, "capture.json")
        info = json.loads(capture.read_bytes())
        if (
            info.get("backup_id") != identity
            or info.get("versions") != captured[identity]["versions"]
        ):
            raise ValueError("capture identity mismatch")
        for name in [
            "capture.json",
            "manifest.json",
            "ledger.sqlite3",
            *("configuration/" + r["path"] for r in info.get("configuration", [])),
        ]:
            q = owned_regular(base, name)
            paths[str(q.relative_to(root))] = q
        for absent in ["failure.json", "ledger.sqlite3-journal", "ledger.sqlite3-wal"]:
            flag = owned_regular(base, absent)
            absent_flags.append(flag)
            if flag.exists():
                raise ValueError("archive changed")

    return paths, absent_flags


def delivery_evidence(settings, day, target, now, clock_reports=None):
    """Require the whole declared set plus matching directory and ledger evidence, without writing."""
    result = {
        "complete": False,
        "coverage_complete": False,
        "generation": None,
        "ready_after": None,
        "delivery_versions": [],
        "pending_count": None,
        "run_outcome": None,
        "session": day,
        "target_session": target,
    }
    try:
        if isinstance(now, str):
            now = datetime.fromisoformat(now)
        if now.tzinfo is None or not day < target:
            raise ValueError("invalid target")
        now = now.astimezone(ZONE)
        from china_stock_sim.market.calendar import TradingCalendar
        from china_stock_sim.market.readiness_calendar import read_calendar

        try:
            cal = read_calendar(settings.root, start=day, end=target, knowledge_cutoff=now.isoformat())
        except sqlite3.OperationalError as exc:
            # Only a transient calendar read may defer this closure. Keep other
            # database failures visible and never infer dates from an old run.
            code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
            if code == sqlite3.SQLITE_INTERRUPT:
                return {**result, "reason": "DELIVERY_CALENDAR_INTERRUPTED"}
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return {**result, "reason": "DELIVERY_CALENDAR_BUSY"}
            raise
        if not cal.ready:
            return {**result, "reason": "DELIVERY_CALENDAR_UNAVAILABLE"}
        between = TradingCalendar(cal.data).between(day, target)
        if not between.ready or between.data != [day, target]:
            return {**result, "reason": "DELIVERY_TARGET_MISMATCH"}
        journal = WorkflowJournal(settings).read_current()
        evening = journal.get("evenings", {}).get(target, {})
        if evening.get("session") != day:
            return {**result, "reason": "EVENING_EVIDENCE_UNAVAILABLE"}
        close = evening.get("last_necessary_run") or {}
        if close.get("session") != day or close.get("target_session") != target:
            close = {}
        result.update(run_outcome=close.get("run_outcome"), run_receipt=close)
        facts = read_runtime_facts(settings, [day, target])
        configured = {a.id for a in settings.accounts}
        fourth = options(settings)
        if fourth:
            configured.add(fourth[0])
        rows = facts.get("accounts", [])
        if (
            facts.get("state") != "READY"
            or len(configured) != 4
            or len(rows) != 4
            or {r["account_id"] for r in rows} != configured
        ):
            return {**result, "reason": "ACCOUNT_EVIDENCE_INCOMPLETE"}
        versions = sorted(
            [r["account_id"], r["account_revision"], r["report_revision"]] for r in rows
        )
        result["delivery_versions"] = versions
        cutoff = datetime.fromisoformat(target + "T09:00:00+08:00")
        times, missing, financial = [], [], []
        ledger = LedgerService(settings)
        for a in rows:
            name = a["account_id"]
            data = a["sessions"][day]
            plan = a["sessions"][target]["plan"] or {}
            statement = data.get("statement") or {}
            if not a.get("simulation_start_session") or a["simulation_start_session"] > target:
                missing.append("activation:" + name)
            if a.get("simulation_start_session") and a["simulation_start_session"] <= day:
                if (
                    statement.get("accounting_status") != "COMPLETE"
                    or statement.get("valuation_status") != "FINAL"
                    or statement.get("requires_restatement")
                    or data["pending_order_count"]
                ):
                    missing.append("daily:" + name)
                else:
                    times.append(_checked_at(statement["processed_at"], now))
            frozen = plan.get("frozen_at")
            if (
                not frozen
                or _checked_at(frozen, now) >= cutoff
                or (plan.get("confirmed_at") and _checked_at(plan["confirmed_at"], now) >= cutoff)
                or a["sessions"][target].get("no_plan_reason") == "MISSED_CUTOFF"
            ):
                missing.append("plan:" + name)
            if a["report_revision"] != a["last_rendered_revision"] or not a.get(
                "report_confirmed_at"
            ):
                missing.append("report:" + name)
            else:
                times.append(_checked_at(a["report_confirmed_at"], now))
            if plan.get("confirmed_at"):
                times.append(_checked_at(plan["confirmed_at"], now))
            financial.append([name, plan, statement])
        if missing:
            return {
                **result,
                "pending_count": len(missing),
                "reason": "FINANCIAL_OR_REPORT_PENDING",
                "missing": missing,
            }
        expect = evening.get("expected_captures", {})
        captured = evening.get("deliveries", {})
        needed = set(expect) | set(captured)
        needed.add(
            _capture_id(day, versions)
            if not any(v.get("versions") == versions for v in expect.values())
            else next(k for k, v in expect.items() if v.get("versions") == versions)
        )
        # Ordinary pending polls use only the bounded journal and ledger projections.
        if not expect:
            return {**result, "reason": "CAPTURE_OBLIGATION_HISTORY_UNAVAILABLE"}
        if set(expect) != needed or set(captured) != needed:
            return {
                **result,
                "reason": "CAPTURE_OBLIGATION_MISMATCH",
                "pending_count": sum(k not in captured or k not in expect for k in needed),
            }
        open_captures = [
            k
            for k in needed
            if not (captured[k].get("sealed_at") or captured[k].get("seal_confirmed_at"))
        ]
        current_rules = policy_digest(validator_sources.sealed_rules())

        def seals(records):
            return {
                k: [
                    r.get("versions"),
                    r.get("captured_at"),
                    r.get("sealed_at") or r.get("seal_confirmed_at"),
                ]
                for k, r in records.items()
            }

        def final_proofs(records):
            eligible = []
            for key, row in records.items():
                receipt = row.get("verification_receipt") or {}
                if (
                    row.get("versions") != versions
                    or receipt.get("state") != "READY"
                    or receipt.get("backup_id") != key
                    or receipt.get("verification_rules_digest") != current_rules
                    or not re.fullmatch(r"[a-f0-9]{64}", str(receipt.get("manifest_sha256")))
                ):
                    continue
                try:
                    at = _checked_at(receipt["checked_at"], now)
                    if at < _checked_at(row.get("sealed_at") or row.get("seal_confirmed_at"), now):
                        continue
                except (KeyError, TypeError, ValueError):
                    continue
                proof = {
                    f: receipt[f]
                    for f in (
                        "state",
                        "backup_id",
                        "manifest_sha256",
                        "verification_rules_digest",
                        "checked_at",
                    )
                }
                eligible.append((at, key, proof))
            return [proof for _, _, proof in sorted(eligible, key=lambda x: (x[0], x[1]))]

        required_seals = seals(captured)
        proofs = final_proofs(captured)
        verify_pending = not proofs
        if open_captures or verify_pending:
            return {
                **result,
                "reason": "BACKUP_DELIVERY_PENDING",
                "pending_count": len(open_captures) + int(verify_pending),
            }
        # Inspect originals only after every recorded prerequisite has a positive receipt.
        directory = owned_regular(settings.root, "data/backups/ledger")
        for folder in directory.glob("daily-workflow-*"):
            if not BACKUP.fullmatch(folder.name):
                continue
            file = owned_regular(settings.root, folder.relative_to(settings.root) / "capture.json")
            if file.exists():
                info = json.loads(file.read_bytes())
                if info.get("backup_id") != folder.name:
                    raise ValueError("capture identity mismatch")
                if folder.name == _capture_id(day, info["versions"]) and folder.name not in needed:
                    return {**result, "reason": "CAPTURE_OBLIGATION_MISMATCH", "pending_count": 1}
        for row in rows:
            receipt = ledger.frozen_plan_receipt(row["account_id"], target_session=target)
            if (
                receipt.get("state") != "READY"
                or receipt.get("plan_id") != row["sessions"][target]["plan"]["plan_id"]
            ):
                return {**result, "reason": "FROZEN_ORIGINAL_UNAVAILABLE"}
            times.append(_checked_at(receipt["frozen_at"], now))
            financial.append(receipt)
        manifest_path = owned_regular(
            settings.root, settings.report.parent.relative_to(settings.root) / ".publication.json"
        )
        report_bytes = manifest_path.read_bytes()
        report = json.loads(report_bytes)
        result["publication_sha256"] = hashlib.sha256(report_bytes).hexdigest()
        signed = sorted(
            [r["account_id"], r["account_revision"], r["report_revision"]]
            for r in report["published"]
        )
        if (
            signed != versions
            or str(settings.report.relative_to(settings.root)) not in report["files"]
        ):
            raise ValueError("report revision mismatch")
        paths, absent_flags = shutdown_dependency_paths(settings.root, manifest_path, report, captured)
        def stamps():
            return {key: file_guard(owned_regular(settings.root, key)) for key in paths}

        def unchanged(prefix):
            latest = WorkflowJournal(settings).read_current().get("evenings", {}).get(target, {})
            updated = latest.get("deliveries") or {}
            return (
                stamps() == guards
                and not any(p.exists() or p.is_symlink() for p in absent_flags)
                and latest.get("expected_captures") == expect
                and seals(updated) == required_seals
                and final_proofs(updated)[: len(prefix)] == prefix
                and latest.get("last_necessary_run") == evening.get("last_necessary_run")
                and read_runtime_facts(settings, [day, target]) == facts
            )

        guards = stamps()
        result["shutdown_dependency_digest"] = policy_digest(guards)

        def guarded_by(prefix):
            return policy_digest(
                [
                    2,
                    str(settings.root),
                    day,
                    target,
                    versions,
                    financial,
                    expect,
                    required_seals,
                    prefix,
                    current_rules,
                    report,
                    guards,
                ]
            )

        saved = {}
        try:
            context = owned_regular(
                settings.root, "reports/dashboard-snapshots/native-delivery-context.json"
            )
            with context.open("rb") as stream:
                raw = stream.read(32769)
            if len(raw) <= 32768:
                saved = json.loads(raw)
        except (OSError, ValueError):
            pass
        previous_proof = saved.get("verified_capture_receipt")
        previous_prefix = (
            proofs[: proofs.index(previous_proof) + 1] if previous_proof in proofs else []
        )
        guard = guarded_by(previous_prefix)
        reuse = (
            previous_prefix
            and previous_proof["backup_id"] == saved.get("verified_capture_id")
            and saved.get("session") == day
            and saved.get("target_session") == target
            and saved.get("complete") is True
            and saved.get("physical_guard") == guard
            and saved.get("delivery_versions") == versions
            and saved.get("physical_attestation")
            == policy_digest([guard, saved.get("generation"), saved.get("ready_after")])
        )
        # Replacing just the report in the original generation formula proves that
        # finances, every required manifest, rules and selected independent proof match.
        from .delivery_reports import equivalent, reference_guards

        references = clock_reports or {}
        reference_stamps = reference_guards(settings, references, report) if references else {}
        clock_key = policy_digest([guard, references, reference_stamps]) if references else None
        clock_cache = saved.get("clock_comparison") or {}
        if references:
            if not isinstance(clock_cache, dict):
                clock_cache = {}
            matches = clock_cache.get("matched")
            reuse = (reuse and isinstance(matches, list) and all(k in references for k in matches)
                     and clock_cache.get("check") == policy_digest([clock_key, saved.get("generation"), matches]))
        if reuse:
            if references and reference_guards(settings, references, report) != reference_stamps:
                result["clock_comparison"] = {"matched": []}
            elif references:
                result["clock_comparison"] = clock_cache
            if not unchanged(previous_prefix) or _checked_at(saved["ready_after"], now) > now:
                raise ValueError("changed delivery dependencies")
            return {
                **result,
                "complete": True,
                "coverage_complete": True,
                "pending_count": 0,
                **{
                    k: saved[k]
                    for k in (
                        "generation",
                        "ready_after",
                        "physical_guard",
                        "physical_attestation",
                        "verified_capture_id",
                        "verified_capture_receipt",
                    )
                },
            }
        closures = []
        manifests = {}
        for identity in sorted(needed):
            cap = captured[identity]
            if not BACKUP.fullmatch(identity) or cap.get("versions") != expect[identity].get(
                "versions"
            ):
                raise ValueError("capture binding mismatch")
            seal = cap.get("sealed_at") or cap.get("seal_confirmed_at")
            if not seal:
                missing.append("seal:" + identity)
                continue
            times.append(_checked_at(seal, now))
            if not ledger.check_workflow_capture(identity, cap["versions"], allow_sealed=True):
                missing.append("capture:" + identity)
                continue
            file = owned_regular(
                settings.root, "data/backups/ledger/" + identity + "/manifest.json"
            )
            checksum = _hash(file)
            closures.append([identity, cap["versions"], checksum, seal])
            manifests[identity] = checksum
        selected = next(
            (p for p in proofs if p["manifest_sha256"] == manifests.get(p["backup_id"])), None
        )
        if selected is None:
            missing.append("final_verification")
        if missing:
            return {
                **result,
                "coverage_complete": True,
                "reason": "BACKUP_DELIVERY_PENDING",
                "pending_count": len(missing),
                "missing": missing,
            }
        for name, digest in report["files"].items():
            if _hash(owned_regular(settings.root, name)) != digest:
                raise ValueError("report bytes mismatch")
        prefix = proofs[: proofs.index(selected) + 1]
        if not unchanged(prefix):
            return {**result, "reason": "DELIVERY_VERSIONS_CHANGED"}
        guard = guarded_by(prefix)
        times.append(_checked_at(selected["checked_at"], now))
        basis = [day, target, versions, financial, closures, current_rules]
        generation = policy_digest([*basis, report, selected])
        if references:
            matched = sorted(k for k, original in references.items()
                             if policy_digest([*basis, original, selected]) == k and equivalent(settings, original, report))
            if reference_guards(settings, references, report) != reference_stamps:
                matched = []
            clock_key = policy_digest([guard, references, reference_stamps])
            result["clock_comparison"] = {"matched": matched, "check": policy_digest([clock_key, generation, matched])}
        ready = max(times).isoformat()
        return {
            **result,
            "coverage_complete": True,
            "complete": True,
            "pending_count": 0,
            "generation": generation,
            "ready_after": ready,
            "verified_capture_id": selected["backup_id"],
            "verified_capture_receipt": selected,
            "physical_guard": guard,
            "physical_attestation": policy_digest([guard, generation, ready]),
        }
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, AttributeError):
        return {**result, "reason": "DELIVERY_EVIDENCE_UNAVAILABLE"}


def necessary_run_end(root, run, *, evidence=None):
    """Read a normal END of the specific owning process, validating its sequence and target run."""
    from io import BytesIO

    from china_stock_sim.runtime.archive import read_verified_archive
    from china_stock_sim.runtime.identity import MAX_MANIFEST_BYTES, read_bytes
    from china_stock_sim.runtime.recording import MAX_EVENT_BYTES

    if run.get("run_outcome") != "COMPLETE":
        raise ValueError("required business run did not close successfully")
    if "delivery_generation" in run or "verified_capture_id" in run:
        if (
            not evidence
            or not evidence.get("generation")
            or not evidence.get("verified_capture_id")
            or evidence["generation"] != run.get("delivery_generation")
            or evidence["verified_capture_id"] != run.get("verified_capture_id")
        ):
            raise ValueError("normal END belongs to a different delivery generation")
    day, ident = run["invocation"]
    if datetime.fromisoformat(day).date().isoformat() != day or not re.fullmatch(
        "[0-9a-f]{32}", ident
    ):
        raise ValueError("invalid invocation identity")
    relative = "logs/runtime/" + day + "/" + ident + ".jsonl"
    path = owned_regular(root, relative)
    raw_guard = None
    if path.exists():
        raw_guard = file_guard(path)
        stream = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            stream.close()
            raise ValueError("invalid invocation receipt")
    else:
        folder = owned_regular(root, "data/backups/runtime/" + day)
        matching = []
        for item in folder.glob("*.manifest.json"):
            header = json.loads(
                read_bytes(owned_regular(root, str(item.relative_to(root))), MAX_MANIFEST_BYTES)
            )
            if any(b["path"] == relative for b in header["manifest"]["boundaries"]):
                _, members = read_verified_archive(root, header["archive_path"])
                if relative in members:
                    matching.append(members[relative])
        longest = max(matching, key=len, default=b"")
        if not longest or any(not longest.startswith(prefix) for prefix in matching):
            raise ValueError("invocation evidence unavailable or ambiguous")
        stream = BytesIO(longest)
    seen = False
    previous = None
    last = {}
    with stream:
        for i, line in enumerate(iter(lambda: stream.readline(MAX_EVENT_BYTES + 1), b""), 1):
            if len(line) > MAX_EVENT_BYTES or not line.endswith(b"\n"):
                raise ValueError("incomplete invocation")
            event = json.loads(line)
            stamp = datetime.fromisoformat(event["recorded_at"])
            if (
                event.get("task") != "workflow"
                or event.get("invocation_id") != ident
                or event.get("sequence") != i
                or (i == 1) != (event.get("event") == "START")
                or stamp.tzinfo is None
                or last
                and (last["event"] == "END" or stamp < previous)
            ):
                raise ValueError("invalid invocation chronology")
            observed = event.get("result") if isinstance(event.get("result"), dict) else {}
            if event.get("run_id") == run["run_id"] or observed.get("run_id") == run["run_id"]:
                scoped = any(
                    row.get("session") == run.get("session")
                    and row.get("target_session") == run.get("target_session")
                    for row in (event, observed)
                )
                owned = event.get("backup_id") in run.get("serviced_backups", [])
                if (scoped and run.get("session") and run.get("target_session")) or owned:
                    seen = True
            last, previous = event, stamp
    if (
        not seen
        or (raw_guard is not None and file_guard(path) != raw_guard)
        or last.get("event") != "END"
        or last.get("result_state") != "COMPLETE"
        or last.get("exit_code") != 0
        or last.get("dropped_events") != 0
        or datetime.fromisoformat(last["recorded_at"]) < datetime.fromisoformat(run["finished_at"])
    ):
        raise ValueError("normal process termination missing")
    return last["recorded_at"]
