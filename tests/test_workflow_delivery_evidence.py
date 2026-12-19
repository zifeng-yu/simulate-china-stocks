import json
import sqlite3
from datetime import datetime
from types import SimpleNamespace

import pytest

from china_stock_sim.application import workflow_delivery_evidence as delivery
from china_stock_sim.market import readiness_calendar

DAY = "2026-12-01"
TARGET = "2026-12-02"
NOW = datetime.fromisoformat("2026-12-01T20:00:00+08:00")
T1 = "2026-12-01T18:30:00+08:00"
T2 = "2026-12-01T18:31:00+08:00"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    accounts = ["account-" + str(i) for i in range(4)]
    settings = SimpleNamespace(
        root=root,
        accounts=[SimpleNamespace(id=k) for k in accounts[:3]],
        report=root / "reports/live.html",
    )
    monkeypatch.setattr(delivery, "options", lambda _: (accounts[3],))
    monkeypatch.setattr(
        readiness_calendar,
        "read_calendar",
        lambda *a, **kw: SimpleNamespace(
            ready=True, data=[{"date": d, "is_trading_day": 1} for d in (DAY, TARGET)]
        ),
    )
    rows = []
    for i, k in enumerate(accounts):
        rows.append(
            dict(
                account_id=k,
                simulation_start_session=DAY,
                account_revision=i,
                report_revision=i + 1,
                last_rendered_revision=i + 1,
                report_confirmed_at=T1,
                sessions={
                    DAY: {
                        "statement": {
                            "accounting_status": "COMPLETE",
                            "valuation_status": "FINAL",
                            "processed_at": T1,
                        },
                        "pending_order_count": 0,
                    },
                    TARGET: {"plan": {"plan_id": k, "frozen_at": T1, "order_count": 0}},
                },
            )
        )
    facts = {"state": "READY", "accounts": rows}
    monkeypatch.setattr(delivery, "read_runtime_facts", lambda *a: facts)
    versions = [[r["account_id"], r["account_revision"], r["report_revision"]] for r in rows]
    identity = delivery._capture_id(DAY, versions)
    folder = root / "data/backups/ledger" / identity
    folder.mkdir(parents=True)
    (folder / "capture.json").write_text(json.dumps({"backup_id": identity, "versions": versions}))
    (folder / "ledger.sqlite3").write_bytes(b"isolated fixture")
    manifest = folder / "manifest.json"
    manifest.write_text("mock manifest")
    captured = {
        "versions": versions,
        "sealed_at": T1,
        "verification_receipt": {
            "state": "READY",
            "backup_id": identity,
            "manifest_sha256": delivery._hash(manifest),
            "checked_at": T2,
            "verification_rules_digest": "rules",
        },
    }
    evening = {
        "session": DAY,
        "expected_captures": {identity: {"versions": versions}},
        "deliveries": {identity: captured},
    }
    journal = {"evenings": {TARGET: evening}}
    monkeypatch.setattr(
        delivery, "WorkflowJournal", lambda s: SimpleNamespace(read_current=lambda: journal)
    )
    monkeypatch.setattr(delivery.validator_sources, "sealed_rules", lambda: ["marker"])
    orig = delivery.policy_digest
    monkeypatch.setattr(
        delivery, "policy_digest", lambda v: "rules" if v == ["marker"] else orig(v)
    )
    monkeypatch.setattr(
        delivery,
        "LedgerService",
        lambda s: SimpleNamespace(
            check_workflow_capture=lambda *a, **kw: True,
            frozen_plan_receipt=lambda name, **kw: dict(state="READY", plan_id=name, frozen_at=T1),
        ),
    )
    settings.report.parent.mkdir(parents=True)
    settings.report.write_text("signed report")
    (settings.report.parent / ".publication.json").write_text(
        json.dumps(
            {
                "published": [
                    dict(zip(("account_id", "account_revision", "report_revision"), v))
                    for v in versions
                ],
                "files": {"reports/live.html": delivery._hash(settings.report)},
            }
        )
    )
    return settings, evening, rows


def test_complete_facts_include_empty_plans_and_generation(setup):
    settings, evening, _ = setup
    ready = delivery.delivery_evidence(settings, DAY, TARGET, NOW)
    assert ready["complete"] and ready["coverage_complete"] and ready["ready_after"] == T2
    assert len(ready["generation"]) == 64 and ready["pending_count"] == 0
    assert "native_observation" not in ready


@pytest.mark.parametrize(
    "failure",
    [
        "conflicting_no_plan",
        "unregistered",
        "unsealed",
        "missing_report",
        "late_commit",
        "different_account",
        "stale_rules",
        "missing_plan",
    ],
)
def test_incomplete_receipts_never_complete(setup, failure):
    settings, evening, rows = setup
    key = next(iter(evening["deliveries"]))
    if failure == "conflicting_no_plan":
        rows[0]["sessions"][TARGET]["no_plan_reason"] = "MISSED_CUTOFF"
    if failure == "unregistered":
        del evening["expected_captures"][key]
    if failure == "unsealed":
        evening["deliveries"][key].pop("sealed_at")
    if failure == "missing_report":
        settings.report.write_text("changed")
    if failure == "late_commit":
        rows[0]["sessions"][TARGET]["plan"]["confirmed_at"] = TARGET + "T09:00:00+08:00"
    if failure == "different_account":
        rows[2]["account_id"] = "foreign"
    if failure == "stale_rules":
        evening["deliveries"][key]["verification_receipt"]["verification_rules_digest"] = "obsolete"
    if failure == "missing_plan":
        rows[1]["sessions"][TARGET]["plan"] = None
    assert delivery.delivery_evidence(settings, DAY, TARGET, NOW)["complete"] is False


def test_positive_delivery_hashes_reused_only_with_current_physical_guards(setup, monkeypatch):
    settings, evening, rows = setup
    first = delivery.delivery_evidence(settings, DAY, TARGET, NOW)
    assert first["complete"]
    context = settings.root / "reports/dashboard-snapshots/native-delivery-context.json"
    context.parent.mkdir(parents=True)
    context.write_text(json.dumps(first))
    original = delivery._hash
    reads = []

    def counted(path):
        reads.append(path)
        return original(path)

    monkeypatch.setattr(delivery, "_hash", counted)
    assert (
        delivery.delivery_evidence(settings, DAY, TARGET, NOW)["generation"] == first["generation"]
    )
    assert not reads
    settings.report.write_text("changed report")
    assert not delivery.delivery_evidence(settings, DAY, TARGET, NOW)["complete"]
    assert reads


def test_inner_run_and_actual_process_end(tmp_path, monkeypatch):
    ident = "a" * 32
    run = "b" * 32
    base = tmp_path / "logs/runtime" / DAY
    base.mkdir(parents=True)
    path = base / (ident + ".jsonl")
    rows = [
        {"sequence": 1, "event": "START", "recorded_at": T1},
        {
            "sequence": 2,
            "event": "OBS",
            "recorded_at": T1,
            "run_id": run,
            "session": DAY,
            "target_session": TARGET,
        },
        {
            "sequence": 3,
            "event": "END",
            "recorded_at": T2,
            "dropped_events": 0,
            "result_state": "COMPLETE",
            "exit_code": 0,
        },
    ]

    def write():
        path.write_text(
            "".join(
                json.dumps({**row, "invocation_id": ident, "task": "workflow"}) + "\n"
                for row in rows
            )
        )

    write()
    receipt = {
        "invocation": [DAY, ident],
        "session": DAY,
        "target_session": TARGET,
        "run_id": run,
        "finished_at": T1,
        "run_outcome": "COMPLETE",
    }
    assert delivery.necessary_run_end(tmp_path, receipt) == T2
    rows[-1]["exit_code"] = 2
    write()
    with pytest.raises(ValueError):
        delivery.necessary_run_end(tmp_path, receipt)

    rows[-1]["exit_code"] = 0
    rows[1]["target_session"] = DAY
    write()
    with pytest.raises(ValueError):
        delivery.necessary_run_end(tmp_path, receipt)
    rows[1]["target_session"] = TARGET
    write()
    full = path.read_bytes()
    path.unlink()
    relative = str(path.relative_to(tmp_path))
    folder = tmp_path / "data/backups/runtime" / DAY
    folder.mkdir(parents=True)
    snapshots = {"prefix": full.splitlines(keepends=True)[0], "closed": full}
    for key in snapshots:
        (folder / (key + ".manifest.json")).write_text(
            json.dumps({"archive_path": key, "manifest": {"boundaries": [{"path": relative}]}})
        )
    from china_stock_sim.runtime import archive

    monkeypatch.setattr(
        archive, "read_verified_archive", lambda root, name: ({}, {relative: snapshots[name]})
    )
    assert delivery.necessary_run_end(tmp_path, receipt) == T2
    snapshots["prefix"] = snapshots["prefix"].replace(b'"START"', b'"OTHER"')
    with pytest.raises(ValueError, match="ambiguous"):
        delivery.necessary_run_end(tmp_path, receipt)


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "missing_account",
        "unsealed",
        "unverified",
        "stale_rules",
        "bad_hash",
        "partial_business",
    ],
)
def test_current_target_gets_its_own_real_end_before_purely_historical_work(
    setup, monkeypatch, fault
):
    from china_stock_sim.application import workflow
    from china_stock_sim.scheduler.state import capture_generation

    settings, scope, rows = setup
    app = object.__new__(workflow.WorkflowApplication)
    app.settings, app.root, app._now = settings, settings.root, lambda: NOW
    entry = next(iter(scope["deliveries"].values()))
    entry["verified_at"] = T2
    monkeypatch.setattr(workflow, "policy_digest", lambda _: "rules")
    if fault == "missing_account":
        rows.pop()
    elif fault == "unsealed":
        entry.pop("sealed_at")
    elif fault == "unverified":
        entry.pop("verification_receipt")
    elif fault == "stale_rules":
        entry["verification_receipt"]["verification_rules_digest"] = "older"
    elif fault == "bad_hash":
        entry["verification_receipt"]["manifest_sha256"] = "0" * 64
    business = {
        "session": DAY,
        "target_session": TARGET,
        "state": "PARTIAL" if fault == "partial_business" else "COMPLETE",
    }
    assert app._needs_target_process_end(business, scope) is (fault is None)
    if fault:
        return

    ident, run = "b" * 32, "r"
    owner = {
        "invocation": [DAY, ident],
        "session": DAY,
        "target_session": TARGET,
        "run_id": run,
        "finished_at": T2,
        "run_outcome": "COMPLETE",
        "capture_generation": capture_generation(scope),
    }
    scope["last_necessary_run"] = owner
    assert app._needs_target_process_end(business, scope)
    path = settings.root / "logs/runtime" / DAY / (ident + ".jsonl")
    path.parent.mkdir(parents=True)
    records = [
        {"event": "START", "sequence": 1, "recorded_at": T1},
        {
            "event": "EVENT",
            "sequence": 2,
            "recorded_at": T2,
            "run_id": run,
            "session": DAY,
            "target_session": TARGET,
        },
        {
            "event": "END",
            "sequence": 3,
            "recorded_at": T2,
            "result_state": "COMPLETE",
            "exit_code": 0,
            "dropped_events": 0,
        },
    ]

    def write():
        path.write_text(
            "".join(
                json.dumps({**r, "task": "workflow", "invocation_id": ident}) + "\n"
                for r in records
            )
        )

    write()
    assert not app._needs_target_process_end(business, scope)
    records[-1]["exit_code"] = 2
    write()
    assert app._needs_target_process_end(business, scope)
    records[-1]["exit_code"] = 0
    write()
    owner["capture_generation"] = "prior"
    assert app._needs_target_process_end(business, scope)


def test_intermediate_audit_and_later_alternate_proof_do_not_move_endpoint(setup, monkeypatch):
    from copy import deepcopy

    settings, evening, _ = setup
    root = settings.root / "data/backups/ledger"
    (current,) = evening["deliveries"]
    versions = evening["deliveries"][current]["versions"]
    old_versions = deepcopy(versions)
    old_versions[0][1] += 1
    old = delivery._capture_id(DAY, old_versions)
    alternate = "daily-workflow-" + "0" * 64
    for identity, revision in ((old, old_versions), (alternate, versions)):
        folder = root / identity
        folder.mkdir()
        (folder / "capture.json").write_text(
            json.dumps({"backup_id": identity, "versions": revision})
        )
        (folder / "manifest.json").write_bytes(b"sealed material")
        (folder / "ledger.sqlite3").write_bytes(b"immutable state")
        evening["deliveries"][identity] = {"versions": revision, "sealed_at": T1}
        evening["expected_captures"][identity] = {"versions": revision}
    first = delivery.delivery_evidence(settings, DAY, TARGET, NOW)
    assert first["complete"] and first["ready_after"] == T2
    assert first["verified_capture_id"] == current
    context = settings.root / "reports/dashboard-snapshots/native-delivery-context.json"
    context.parent.mkdir(parents=True)
    context.write_text(json.dumps(first))

    alternate_proof = {
        **first["verified_capture_receipt"],
        "backup_id": alternate,
        "manifest_sha256": delivery._hash(root / alternate / "manifest.json"),
    }
    after = deepcopy(evening)
    after["deliveries"][old].update(verification_receipt={"state": "WAITING"}, units_completed=900)
    after["deliveries"][alternate]["verification_receipt"] = {
        **alternate_proof,
        "checked_at": DAY + "T18:35:00+08:00",
    }
    # Different current snapshots at start/end emulate a real concurrent optional check.
    n = 0

    def changing():
        nonlocal n
        n += 1
        return {"evenings": {TARGET: deepcopy(evening if n == 1 else after)}}

    monkeypatch.setattr(
        delivery, "WorkflowJournal", lambda _: SimpleNamespace(read_current=changing)
    )
    original_hash = delivery._hash
    monkeypatch.setattr(delivery, "_hash", lambda _: pytest.fail("unnecessary full recheck"))
    for _ in range(2):
        second = delivery.delivery_evidence(settings, DAY, TARGET, NOW)
        for key in (
            "complete",
            "generation",
            "verified_capture_id",
            "verified_capture_receipt",
            "ready_after",
            "physical_guard",
        ):
            assert second[key] == first[key]

    # An earlier or tied valid proof wins; an earlier misbound manifest cannot supersede it.
    monkeypatch.setattr(delivery, "_hash", original_hash)
    proof = after["deliveries"][alternate]["verification_receipt"]
    proof.update(checked_at=T1, manifest_sha256="b" * 64)
    assert delivery.delivery_evidence(settings, DAY, TARGET, NOW)["verified_capture_id"] == current
    proof.update(alternate_proof)
    new = delivery.delivery_evidence(settings, DAY, TARGET, NOW)
    assert new["verified_capture_id"] == alternate and new["ready_after"] == T2
    proof["checked_at"] = T1
    assert delivery.delivery_evidence(settings, DAY, TARGET, NOW)["ready_after"] == T1
    (root / old / "failure.json").write_bytes(b"detected failure")
    assert not delivery.delivery_evidence(settings, DAY, TARGET, NOW)["complete"]


def test_new_necessary_end_declines_other_generation_before_opening_original(tmp_path):
    run = {"run_outcome": "COMPLETE", "delivery_generation": "g1", "verified_capture_id": "id1"}
    for context in (
        None,
        {},
        {"generation": "g2", "verified_capture_id": "id1"},
        {"generation": "g1", "verified_capture_id": "id2"},
    ):
        with pytest.raises(ValueError, match="different delivery generation"):
            delivery.necessary_run_end(tmp_path, run, evidence=context)

def intermediate_capture(settings, scope):
    from copy import deepcopy
    current_id = next(iter(scope["expected_captures"]))
    previous = deepcopy(scope["expected_captures"][current_id]["versions"])
    previous[-1][2] -= 1
    identity = delivery._capture_id(DAY, previous)
    base = settings.root / "data/backups/ledger" / identity
    base.mkdir()
    (base / "capture.json").write_text(json.dumps({"backup_id": identity, "versions": previous}))
    (base / "manifest.json").write_text("sealed intermediate bytes")
    (base / "ledger.sqlite3").write_bytes(b"fixture database")
    scope["expected_captures"][identity] = {"versions": previous}
    scope["deliveries"][identity] = {"versions": previous, "sealed_at": T1}
    return identity, current_id


def target_app(settings, scope, monkeypatch):
    from china_stock_sim.application import workflow
    monkeypatch.setattr(workflow, "policy_digest", lambda _: "rules")
    app = object.__new__(workflow.WorkflowApplication)
    app.root, app.settings, app._now = settings.root, settings, lambda: NOW
    app.scheduled = False
    app._target_archive_scope = lambda *_: scope
    return app


@pytest.mark.parametrize("code, reason", [
    (sqlite3.SQLITE_INTERRUPT, "DELIVERY_CALENDAR_INTERRUPTED"),
    (sqlite3.SQLITE_BUSY, "DELIVERY_CALENDAR_BUSY"),
    (sqlite3.SQLITE_LOCKED, "DELIVERY_CALENDAR_BUSY"),
    (sqlite3.SQLITE_BUSY_SNAPSHOT, "DELIVERY_CALENDAR_BUSY"),
])
def test_transient_calendar_error_defers_close_until_clean_read(setup, monkeypatch, code, reason):
    settings, scope, _ = setup
    app = target_app(settings, scope, monkeypatch)
    app.scheduled = True
    app._run_archive_verifications = lambda business: business
    original = readiness_calendar.read_calendar

    def unavailable(*args, **kwargs):
        error = sqlite3.OperationalError("private connection detail")
        error.sqlite_errorcode = code
        raise error

    monkeypatch.setattr(readiness_calendar, "read_calendar", unavailable)
    business = {"state": "COMPLETE", "session": DAY, "target_session": TARGET}
    out = app._verify_sealed_deliveries(business)
    assert out["state"] == "PARTIAL" and out["reason"] == reason
    assert out["pending_archive_count"] == 1
    assert "target_close_witness" not in out and "private connection detail" not in str(out)
    assert app._weekly_drill(out) is out
    monkeypatch.setattr(readiness_calendar, "read_calendar", original)
    assert delivery.delivery_evidence(settings, DAY, TARGET, NOW)["complete"]


def test_calendar_io_error_is_not_reported_as_a_retryable_interruption(setup, monkeypatch):
    settings, _, _ = setup

    def fail(*args, **kwargs):
        error = sqlite3.OperationalError()
        error.sqlite_errorcode = sqlite3.SQLITE_IOERR
        raise error

    monkeypatch.setattr(readiness_calendar, "read_calendar", fail)
    with pytest.raises(sqlite3.OperationalError):
        delivery.delivery_evidence(settings, DAY, TARGET, NOW)


@pytest.mark.parametrize("damage", ["intermediate_manifest_missing", "fake_final_hash", "unregistered"])
def test_scheduler_cannot_close_a_target_on_soft_receipts_alone(setup, monkeypatch, damage):
    settings, scope, _ = setup
    middle, current = intermediate_capture(settings, scope)
    app = target_app(settings, scope, monkeypatch)
    app._run_archive_verifications = lambda business: business
    if damage == "intermediate_manifest_missing":
        (settings.root / "data/backups/ledger" / middle / "manifest.json").unlink()
    elif damage == "fake_final_hash":
        scope["deliveries"][current]["verification_receipt"]["manifest_sha256"] = "0"*64
    else:
        scope["expected_captures"] = {}
    out = app._verify_sealed_deliveries({"state":"COMPLETE", "session":DAY, "target_session":TARGET})
    assert out["state"] == "PARTIAL" and not out.get("target_close_required") and out["pending_archive_count"] >= 1
    if damage == "intermediate_manifest_missing":
        assert "manifest:" + middle in out["target_delivery_missing"]
    if damage == "fake_final_hash":
        assert "final_verification" in out["target_delivery_missing"]


def test_intermediate_verification_waits_for_real_target_end_then_is_serviced(setup, monkeypatch):
    from china_stock_sim.scheduler.state import capture_generation, legacy_capture_generation

    settings, scope, _ = setup
    middle, current = intermediate_capture(settings, scope)
    app = target_app(settings, scope, monkeypatch)
    app.steps, app.current_backup_id, app.run_id = [], current, "needed"
    app.journal = SimpleNamespace(pending_archive_verifications=lambda *args: [middle])
    app.ledger = SimpleNamespace(pending_workflow_backups=lambda: [])
    app._remaining, app._backup_budget = lambda:120, lambda:120
    visits = []
    app._verify_backup = lambda key: visits.append(key) or {"state":"READY"}
    business = {"session":DAY, "target_session":TARGET, "state":"COMPLETE"}
    from china_stock_sim.runtime import recording

    # A direct invocation cannot emit a process END; it still services real queued work.
    direct = app._verify_sealed_deliveries(business)
    assert direct["state"] == "PARTIAL" and direct["reason"] == "TARGET_PROCESS_END_UNOBSERVED"
    assert visits == [middle] and not direct.get("target_close_required")
    visits.clear()
    app.scheduled = True
    monkeypatch.setattr(recording, "_now", lambda: T2)
    def close_observed():
        close = app._verify_sealed_deliveries(business)
        assert close["state"] == "COMPLETE" and close["target_close_required"] and visits == []
        witness = close["target_close_witness"]
        assert witness["verified_capture_id"] == current
        scope["last_necessary_run"] = {**witness, "invocation":recording.invocation_location(),
                                      "run_id":app.run_id, "finished_at":T2, "run_outcome":"COMPLETE"}
        return {**close, "run_id":app.run_id}, 0
    close, exit_code = recording.run_observed(settings.root, "workflow", close_observed, scheduled=True)
    assert exit_code == 0
    witness = close["target_close_witness"]
    assert not app._needs_target_process_end(business, scope)
    assert app._verify_sealed_deliveries(business)["state"] == "COMPLETE" and visits == [middle]
    old_generation = legacy_capture_generation(scope)
    for rules in ("old", "rules"):
        row = scope["deliveries"][middle]
        later = '2026-12-01T18:35:00+08:00'
        row.update(verified_at=later, verification_receipt={"state":"READY", "backup_id":middle,
                   "manifest_sha256":"a"*64, "verification_rules_digest": rules, "checked_at":later})
        assert capture_generation(scope, current) == witness["capture_generation"]
        assert not app._needs_target_process_end(business, scope)

    owner = scope["last_necessary_run"]
    for field in ("delivery_generation","verified_capture_id"):
        owner.pop(field)
    owner["capture_generation"] = old_generation
    assert not app._needs_target_process_end(business, scope)


def _clock_index(stamp, *, cash=100, text='100.00', link='audit.json'):
    rows = [{"account": {"cash": cash, "snapshot_at": stamp, "last_rendered_revision": 1},
             "snapshot_at": stamp, "report_revision": i + 1,
             "trading": {"knowledge_cutoff": stamp}} for i in range(4)]
    blocks = {"report-data": rows, **{f"history-{i}": {"snapshot_at": stamp, "cash": cash} for i in range(4)}}
    body = ''.join(f'<script type="application/json" id="{key}">{json.dumps(value)}</script>'
                   for key, value in blocks.items())
    return f'<main><p>最终总资产（元）<b>{text}</b></p><a href="{link}">审计</a></main>' + body


@pytest.mark.parametrize('change', [
    'render_only', 'audit_amount', 'export_amount', 'rendered_amount', 'embedded_amount',
    'financial_link', 'intermediate_manifest', 'ledger_statement', 'missing_original', 'wrong_generation',
])
def test_first_financial_report_requires_the_same_physical_and_report_economics(setup, change):
    from china_stock_sim.application.delivery_reports import preserve_inputs

    settings, scope, rows = setup
    middle, _ = intermediate_capture(settings, scope)
    path = settings.report.parent / '.publication.json'
    old = json.loads(path.read_bytes())
    audit = settings.report.parent / 'audit.json'
    audit.write_text('{"cash":100}')
    old['files']['reports/audit.json'] = delivery._hash(audit)
    settings.report.write_text(_clock_index(T1))
    old['files']['reports/live.html'] = delivery._hash(settings.report)

    def history(at, amount):
        import hashlib
        body = f'account_id,snapshot_at,amount_fen\nA,{at},{amount}\n'.encode()
        digest = hashlib.sha256(body).hexdigest()
        name = f'reports/A-all-trades-{digest[:16]}.csv'
        (settings.root / name).write_bytes(body)
        return name, digest

    first_name, sha = history(T1, 100)
    old['files'][first_name] = sha
    path.write_text(json.dumps(old))
    first = delivery.delivery_evidence(settings, DAY, TARGET, NOW)
    assert first['complete']
    preserve_inputs(settings, old)
    current = json.loads(path.read_bytes())
    current['files'].pop(first_name)
    next_name, sha = history(T2, 101 if change == 'export_amount' else 100)
    current['files'][next_name] = sha
    if change == 'audit_amount':
        audit.write_text('{"cash":101}')
        current['files']['reports/audit.json'] = delivery._hash(audit)
    settings.report.write_text(_clock_index(
        T2, cash=101 if change == 'embedded_amount' else 100,
        text='100.01' if change == 'rendered_amount' else '100.00',
        link='another-audit.json' if change == 'financial_link' else 'audit.json'))
    current['files']['reports/live.html'] = delivery._hash(settings.report)
    path.write_text(json.dumps(current))
    if change == 'intermediate_manifest':
        (settings.root / 'data/backups/ledger' / middle / 'manifest.json').write_text('different seal')
    if change == 'ledger_statement':
        rows[0]['sessions'][DAY]['statement']['closing_cash_fen'] = 1
    if change == 'missing_original':
        digest = old['files']['reports/live.html']
        (settings.root / 'data/normalized/project-audit-evidence' / (digest + '.evidence')).unlink()
    key = 'f' * 64 if change == 'wrong_generation' else first['generation']
    candidate = delivery.delivery_evidence(settings, DAY, TARGET, NOW, {key: old})
    assert candidate['complete'] and candidate['generation'] != first['generation']
    assert candidate['clock_comparison']['matched'] == ([key] if change == 'render_only' else [])
    # True and false results both reuse guarded evidence; a missing historical
    # input does not force the current dashboard to reread every archive on every tick.
    context = settings.root / 'reports/dashboard-snapshots/native-delivery-context.json'
    context.parent.mkdir(parents=True, exist_ok=True)
    context.write_text(json.dumps(candidate))
    from unittest.mock import patch
    with patch.object(delivery, '_hash', side_effect=AssertionError('unexpected cold read')):
        second = delivery.delivery_evidence(settings, DAY, TARGET, NOW, {key: old})
    assert second['clock_comparison'] == candidate['clock_comparison']


def test_clock_reference_is_immutable_and_idempotent(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from china_stock_sim.scheduler.delivery_clock import remember_report

    key = 'a' * 64
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: remember_report(tmp_path, key, b'{"a":1}'), range(12)))
    remember_report(tmp_path, key, b'{"a":1}')
    with pytest.raises(ValueError):
        remember_report(tmp_path, key, b'{"a":2}')
    assert (tmp_path / 'reports/dashboard-snapshots/clock-publications' / (key + '.json')).read_bytes() == b'{"a":1}'
