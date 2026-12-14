"""Operational receipts from the normal collector paths and their strictly scoped projections."""
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta
from http.client import IncompleteRead
from types import SimpleNamespace

import pytest
from test_disclosure_data import CASE, TARGET, collector, fake_source
from test_disclosure_data import root as root
from test_market_pending_event_ranges import CODE, run, wanted
from test_market_pending_event_ranges import environment as environment
from test_workflow_net_runtime import project as project

from china_stock_sim.application.event_conflict_impact import conflict_impact
from china_stock_sim.market import events
from china_stock_sim.market.conflict_watch import update_conflict_watch
from china_stock_sim.market.disclosure_diagnostics import required_evidence
from china_stock_sim.market.providers import http
from china_stock_sim.market.providers.disclosures import DisclosureHTTPError
from china_stock_sim.market.repository import MarketRepository
from china_stock_sim.market.service import MarketDataService
from china_stock_sim.reporting.trading_diagnostics import diagnostic_lines
from china_stock_sim.scheduler.trading_diagnostics import trading_diagnostics


def test_required_directory_actual_dispatch_and_clocks(root):
    calls = []
    def fail(_kind, _params):
        raise DisclosureHTTPError(message="controlled", retryable=True, transport_phase="RESPONSE_BODY",
                                  transport_reason="WORKER_TIMEOUT")
    actor = collector(root, fake_source(fail, calls))
    collection = actor.run(**CASE)
    gaps = collection["required_evidence"]
    failed = next(g for g in gaps if g.get("last_source_reason") == "WORKER_TIMEOUT")
    assert failed["kind"] == "COVERAGE_GAP" and failed["pending_page"] == failed["last_page"] == 1
    assert failed["last_operation"] == "RESPONSE_BODY"
    assert failed["remaining_seconds"] > 0
    due = datetime.fromisoformat(TARGET + "T09:00:00+08:00")
    future = (due + timedelta(seconds=2)).isoformat()
    raw = {"state": "PARTIAL", "next_retry_at": future, "issues": [
        {"kind": "DOCUMENT_FIELDS_PENDING", "scope": [CODE, "cn:123"],
         "evidence_reason": "PERIOD_UNVERIFIED"}],
        "earlier_collection": {"issues": [{"kind": "CANDIDATE_DATA_PENDING", "scope": ["SZ000001"]}]}}
    row, = required_evidence(raw, {}, TARGET, due - timedelta(seconds=1))
    assert row["reason"] == "PERIOD_UNVERIFIED" and row["next_retry_at"] is None
    assert row["next_condition"] == "NO_SCHEDULED_CHANCE_BEFORE_CUTOFF"
    late, = required_evidence(raw, {}, TARGET, due)
    assert late["remaining_seconds"] == 0 and late["next_condition"] == "CUTOFF_REACHED"
    assert required_evidence({"state": "COMPLETE", **{"issues": raw["issues"]}}, {}, TARGET, due) == []


def test_truncated_body_is_retryable_and_partial_bytes_never_parsed(monkeypatch):
    partial = IncompleteRead(b"private fabricated bytes", 40)
    def read(_size):
        raise partial
    response = SimpleNamespace(status=200, read=read)
    opener = SimpleNamespace(open=lambda *a, **k: nullcontext(response))
    monkeypatch.setattr(http, "build_opener", lambda *_: opener)
    with pytest.raises(http.HTTPProviderError) as err:
        http._download("https://datacenter-web.eastmoney.com/api/data/v1/get", 3)
    assert err.value.category == "NETWORK" and err.value.retryable
    assert err.value.transport_reason == "INCOMPLETE_RESPONSE"
    assert err.value.transport_phase == "RESPONSE_BODY"
    assert "private" not in str(err.value)
    with pytest.raises(http.HTTPProviderError) as rejected:
        http._download("https://invalid.invalid/no", 3)
    assert rejected.value.category == "CONFIGURATION" and not rejected.value.retryable


def test_disagreement_count_changed_value_case_alias_lots_and_separate_targets(tmp_path):
    details = ["CONFLICT_CASH_PER_SHARE"]
    event = {"code": "SH600900", "event_id": "id", "record_date": "2017-08-03", "evidence": [
        {"provider": "example", "event_id": "original", "terms": {"cash_per_share": "0.3"}}],
        "conflict_evidence": [{"kind": "SOURCE_PLAN_MISMATCH", "plan_value": "0.5"}]}
    t = "2026-12-05T18:10:00+08:00"
    def observe(root, event, details, job_id, stamp):
        result, = update_conflict_watch(root, event["code"], [{**event, "conflicts": details}], job_id, stamp,
                                        complete=True)
        return result
    one, first = observe(tmp_path, event, details, "a", t)
    again, change = observe(tmp_path, event, details, "a", t)
    assert first and not change and one == again
    second, change = observe(tmp_path, {**event, "fetched_at": t}, details, "b", t)
    assert not change and second["occurrences"] == 2
    new, change = observe(tmp_path, {**event, "conflict_evidence": [{"plan_value": "0.6"}]}, details, "c", t)
    assert change and new["occurrences"] == 1 and new["value_fingerprint"] != one["value_fingerprint"]
    changed, switch = observe(tmp_path, event, details, "b", t)
    assert switch and changed["occurrences"] == 2  # A→B→A even within same A job
    assert not observe(tmp_path, event, details, "b", t)[1]
    update_conflict_watch(tmp_path, event["code"], [], "x", t, complete=False)
    assert not observe(tmp_path, event, details, "b", t)[1]
    update_conflict_watch(tmp_path, event["code"], [], "x", t, complete=True)
    assert observe(tmp_path, event, details, "b", t)[1]
    class Book:
        def corporate_action_cases(self, account, **kwargs):
            if account == "unavailable":
                raise ValueError("unreadable")
            return [{"event_ids": ["original"], "status": "PENDING"}] if account == "sold" else []
        def lots(self, account, at, **kwargs):
            assert at == event["record_date"] and kwargs["code"] == event["code"]
            return [{"quantity": 100}] if account == "held" else []
    report, = conflict_impact(Book(), ["sold", "held", "other", "unavailable"], "2026-12-04", [second])
    assert report["affected_accounts"] == ["sold", "held"] and report["unknown_accounts"] == ["unavailable"]
    without, = conflict_impact(Book(), ["other"], "2026-12-04", [second])
    assert without["impact_scope"] == "NO_EXPOSURE_IDENTIFIED"
    future, = conflict_impact(Book(), ["other"], "2017-08-02", [second])
    assert future["impact_scope"] == "UNKNOWN"
    phase = {"phase": "data", "session": "2026-12-04", "target_session": "2026-12-07",
             "result": {"event_conflict_summary": [report]}, "state": "COMPLETE"}
    phases = [phase, {**phase, "target_session": "2026-12-08", "result": {"event_conflict_summary": []}}]
    current = trading_diagnostics(phases, phase["session"], phase["target_session"], {})
    line, = diagnostic_lines(current)
    assert "同值已见2次" in line and "sold、held" in line and "unavailable" in line
    clear = {**phase, "result": {"event_conflict_summary": []}}
    assert trading_diagnostics([*phases, clear], phase["session"], phase["target_session"], {})["event_conflict_summary"]
    clear["result"]["event_conflict_checked_codes"] = ["SH600900"]
    assert not trading_diagnostics([*phases, clear], phase["session"], phase["target_session"], {})["event_conflict_summary"]


def test_cross_midnight_checks_new_raw_and_any_real_change_is_normalized(environment, monkeypatch):
    root, clock, calls, sources = environment
    day = "2026-10-28"
    clock.now = datetime.fromisoformat(day + "T20:00:00+08:00")
    request = replace(wanted(candidates=(CODE,)), as_of=day, include_indices=False)
    east = sources["eastmoney"]
    east.provider_id = "eastmoney_events"
    original = east.fetch
    row = {"SECURITY_CODE": CODE[2:], "ASSIGN_PROGRESS": "董事会预案", "PLAN_NOTICE_DATE": "2026-10-20",
           "PRETAX_BONUS_RMB": "1.5", "EX_DIVIDEND_DAYS": "6"}
    def source(query, params):
        response = original(query, params)
        return {**response, "rows": [dict(row)], "fields": sorted(row)} if query == "events" else response
    monkeypatch.setattr(east, "fetch", source)
    normalize = events.normalize_eastmoney_events
    normalized = []
    def spy(*args, **kwargs):
        normalized.append(args[2])
        return normalize(*args, **kwargs)
    monkeypatch.setattr(events, "normalize_eastmoney_events", spy)
    opts = {"reuse_business_session": True}
    assert run(environment, request, **opts)["state"] == "COMPLETE"
    repo, service = MarketRepository(root), MarketDataService(root)
    first = service.events(CODE, knowledge_cutoff=clock()).as_dict()
    old = set(r["id"] for r in repo.select("event_batch"))
    clock.now += timedelta(hours=12)
    row["EX_DIVIDEND_DAYS"] = "5"
    old_calls = len(calls)
    next_day = run(environment, request, **opts)
    assert len(calls) >= old_calls + 2 and next_day["unchanged_source_batches"] == 2
    assert old == {r["id"] for r in repo.select("event_batch")}
    assert len(normalized) == 1 and first == service.events(CODE, knowledge_cutoff=clock()).as_dict()
    last_coverage = repo.select("coverage")[-1]
    sources_now = repo.read_validated_raw(last_coverage["raw_ref"])["dependencies"]
    assert {repo.read_validated_raw(ref)["fetched_at"] for ref in sources_now} == {clock().isoformat()}
    clock.now += timedelta(days=1)
    row["PRETAX_BONUS_RMB"] = "2"
    assert run(environment, request, **opts)["state"] == "COMPLETE"
    assert len(normalized) == 2 and {r["id"] for r in repo.select("event_batch")} != old
    assert {r["id"] for r in repo.by_ids(list(old))} == old
    assert first != service.events(CODE, knowledge_cutoff=clock()).as_dict()


def test_fresh_identical_source_after_its_publication_date_renormalizes_the_future_flag(environment, monkeypatch):
    root, clock, _, sources = environment
    day = "2026-10-28"
    clock.now = datetime.fromisoformat(day + "T20:00:00+08:00")
    wanted_scope = replace(wanted(candidates=(CODE,)), as_of=day, include_indices=False)
    east = sources["eastmoney"]
    east.provider_id = "eastmoney_events"
    fetch = east.fetch
    row = {"SECURITY_CODE": CODE[2:], "ASSIGN_PROGRESS": "实施方案", "PLAN_NOTICE_DATE": "2026-09-15",
           "NOTICE_DATE": "2026-10-29", "PRETAX_BONUS_RMB": "1.5"}
    def same_source(query, params):
        result = fetch(query, params)
        return {**result, "rows": [dict(row)], "fields": sorted(row)} if query == "events" else result
    monkeypatch.setattr(east, "fetch", same_source)
    normalized = []
    normalize = events.normalize_eastmoney_events
    def trace(*args, **kwargs):
        result = normalize(*args, **kwargs)
        normalized.append(result[0]["conflicts"])
        return result
    monkeypatch.setattr(events, "normalize_eastmoney_events", trace)
    run(environment, wanted_scope, reuse_business_session=True)
    assert normalized == [["PUBLICATION_DATE_AFTER_FETCH"]]
    clock.now += timedelta(hours=12)
    run(environment, wanted_scope, reuse_business_session=True)
    assert normalized == [["PUBLICATION_DATE_AFTER_FETCH"], []]


@pytest.mark.parametrize("stage", ["OPEN", "RESPONSE_BODY"])
def test_real_parent_timeout_stage_and_replay(project, monkeypatch, stage):
    import subprocess
    import sys
    from pathlib import Path

    from test_workflow_net_runtime import DAY, TARGET, _rows, row_value

    from china_stock_sim.runtime import net_time, net_time_history, recording

    script = """
import sys,time
from types import SimpleNamespace
from contextlib import nullcontext
from china_stock_sim.market.providers import http
from china_stock_sim.runtime.net_time import transport_worker
def read(n):
    time.sleep(4)
    return b'{}'
def headers(*args,**kw):
    time.sleep(4 if sys.argv[1]=='OPEN' else .025)
    return nullcontext(SimpleNamespace(status=200,read=read))
with transport_worker():
    http.build_opener=lambda *args: SimpleNamespace(open=headers)
    http._download("https://datacenter-web.eastmoney.com/api/data/v1/get", 5)
"""
    from datetime import timezone
    launch = subprocess.run
    def isolated(args, **kwargs):
        env = kwargs["env"]
        env["PYTHONPATH"] = str(Path(net_time.__file__).resolve().parents[2])
        return launch([sys.executable, "-B", "-c", script, stage], **kwargs)
    result = {"target_session": TARGET, "state": "COMPLETE"}
    def work():
        marker = net_time.scope_round_started()
        with monkeypatch.context() as child:
            child.setattr(subprocess, "run", isolated)
            with pytest.raises(http.HTTPProviderError) as err:
                http.fetch_json("https://datacenter-web.eastmoney.com/api/data/v1/get", timeout=.6)
            assert (err.value.category, err.value.transport_phase) == ("LOCAL_TIMEOUT", stage)
        net_time.scope_round_finished(marker, result)
        return result, 0
    assert recording.run_observed(project, "workflow", work) == (result, 0)
    rows = _rows(project)
    route, = [r for r in rows if r.get("kind") == "workflow.net_transport"]
    assert route["net_coverage"] is False and route["net_last_phase"] == stage
    assert route["net_child_started"][0] <= route["net_last_boundary"][0] < route["net_to"][0]
    assert route["net_interval_count"] == int(stage == "RESPONSE_BODY")
    before, after = [datetime.fromtimestamp(row["net_clock"][0] / 1e6, timezone.utc) for row in (rows[0], rows[-1])]
    raw = net_time_history.replay_net(project, before, after, now=after + timedelta(seconds=1), delivered=True, target=TARGET)
    view = net_time.read_target_net(project, DAY, TARGET, now=after, through=after, delivered=True, start=before)
    assert row_value(raw) == row_value(view)
    assert view["upper_seconds"] - view["lower_seconds"] > .3


def test_public_projection_accepts_only_applicable_fields_and_suppresses_after_freeze():
    from china_stock_sim.scheduler.trading_diagnostics import phase_fields
    day, target = "2026-12-04", "2026-12-07"
    source = {"required_evidence": [{"scope": ["SH", day, day, "/private/path"], "kind": "COVERAGE_GAP",
                                     "debug": "opaque-private", "last_source": "https://private"}],
              "event_conflict_summary": [], "raw": "opaque-private"}
    fields = phase_fields("strategy_four", source)
    assert set(fields) == {"required_evidence"} and "private" not in repr(fields)
    assert phase_fields("settlement", source) == {}
    phase = {"phase": "strategy_four", "account_id": "S4", "session": day, "target_session": target,
             "state": "PARTIAL", "result": fields}
    assert trading_diagnostics([phase], day, target, {"account_id": "S4", "state": "WAITING_DATA"})["required_evidence"]
    assert not trading_diagnostics([phase], day, target, {"account_id": "S4", "state": "COMPLETE"})["required_evidence"]
