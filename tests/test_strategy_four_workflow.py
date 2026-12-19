"""Isolation, resource boundaries and read-only presentation for the fourth strategy."""

from datetime import datetime, timedelta
from time import monotonic

import pytest
from execution_fixtures import execution_book
from test_evening_readiness import NOW as LEGACY_NOW
from test_evening_readiness import ready_book, strategy_world
from test_strategy_four_application import ACCOUNT, NOW, D, N, add_execution_day, add_late_risk, env

from china_stock_sim.application.workflow import WorkflowApplication
from china_stock_sim.application.workflow_strategy_four import optional_round
from china_stock_sim.common.strategy_four_runtime import LOCAL_CONFIG, options
from china_stock_sim.ledger import LedgerService
from china_stock_sim.readiness import status as shutdown
from china_stock_sim.reporting.run_home import render_home
from china_stock_sim.scheduler.state import WorkflowJournal
from china_stock_sim.scheduler.status import build_status

assert env and execution_book and ready_book and strategy_world


def enable(settings, *, account=ACCOUNT, seconds=120):
    settings.raw["strategy_four"] = {
        "enabled": True,
        "account_id": account,
        "budget_seconds": seconds,
    }


def test_production_opt_in_is_local_and_conflicting_configuration_is_rejected(env):
    settings, *_ = env
    assert options(settings) is None
    path = settings.root / LOCAL_CONFIG
    path.write_text(f'enabled = true\naccount_id = "{ACCOUNT}"\n')
    assert options(settings) == (ACCOUNT, 120)
    enable(settings)
    with pytest.raises(ValueError, match="S4_CONFIGURATION_INVALID"):
        options(settings)


def new_workflow(env, monkeypatch):
    settings, repo, market, _, _ = env
    current = [datetime.fromisoformat(NOW)]

    def clock():
        return current[0]

    book = LedgerService(settings, market=market, clock=clock, test_mode=True)
    settings.raw["market"]["enabled"] = False
    app = WorkflowApplication(settings, market=market, ledger=book, clock=clock, test_mode=True)

    def forbidden(*_a, **_kw):
        pytest.fail("S4 cache-only workflow must not call providers.")

    monkeypatch.setattr(market, "update", forbidden)
    monkeypatch.setattr(
        "china_stock_sim.application.workflow_strategy_four.DisclosureCollector", forbidden
    )
    return settings, repo, book, app, current


def test_evening_scheduler_rechecks_cold_frozen_original(env, monkeypatch):
    settings, _, book, app, _ = new_workflow(env, monkeypatch)
    enable(settings)
    assert app.run()["strategy_four"]["state"] == "FROZEN"
    plan = book.get_plan(ACCOUNT, target_session=N)
    path = settings.root / plan["document"]["path"]
    original = path.read_bytes()
    account_state = book.revision_state(ACCOUNT)
    before = settings.database.read_bytes()
    monkeypatch.setattr("china_stock_sim.ledger.decision_evidence.verification_identity", lambda: "e" * 64)
    assert book.frozen_plan_receipt(ACCOUNT, target_session=N)["state"] == "UNAVAILABLE"
    app.deadline = monotonic() + 120
    app.scheduled = True
    schedule = app._schedule()
    path.write_bytes(b'{"corrupted_test_original":true}')
    for _ in range(2):
        pending = app._combined_evening(D, schedule, False)
        assert pending["reason"] == "FROZEN_PROOF_PENDING"
        assert book.frozen_plan_receipt(ACCOUNT, target_session=N)["state"] == "UNAVAILABLE"
    path.write_bytes(original)
    app._combined_evening(D, schedule, False)
    checked = book.frozen_plan_receipt(ACCOUNT, target_session=N)
    assert checked["state"] == "READY" and checked["plan_id"] == plan["plan_id"]
    assert book.revision_state(ACCOUNT) == account_state
    assert settings.database.read_bytes() == before


def test_optional_real_workflow_freezes_settles_once_and_renders(env, monkeypatch):
    settings, repo, book, app, clock = new_workflow(env, monkeypatch)
    before = app.run()
    assert before["state"] == "COMPLETE" and "strategy_four" not in before
    assert book.get_plan_header(ACCOUNT, target_session=N) is None
    enable(settings)

    called = []
    standard_report = app._report

    def report(**kw):
        called.append(("report", book.get_plan_header(ACCOUNT, target_session=N) is not None))
        return standard_report(**kw)

    monkeypatch.setattr(app, "_report", report)
    first = app.run()
    assert first["state"] == "COMPLETE" and first["strategy_four"]["state"] == "FROZEN", first
    assert called and not any(frozen for _, frozen in called)
    frozen = book.get_plan(ACCOUNT, target_session=N)
    initial_status = shutdown.build_status(settings, clock[0])
    assert initial_status["strategy_four"]["ready"], initial_status
    assert "首个交易日" in initial_status["strategy_four"]["summary"]
    assert book.daily_statement(ACCOUNT, D) is None
    before_book = app.settings.database.read_bytes()
    inspected = app.inspect()
    assert inspected["strategy_four"]["state"] == "READY"
    assert app.settings.database.read_bytes() == before_book
    replay = app.run()
    assert replay["strategy_four"]["reason"] == "FROZEN_PLAN_EXISTS", replay
    assert replay["strategy_four"]["plan_id"] == frozen["plan_id"]
    html = app.settings.report.read_text()
    assert "策略四最近冻结依据" in html and "同期间业绩上修" in html

    add_execution_day(repo, N)
    add_late_risk(repo)
    clock[0] = datetime.fromisoformat(N + "T21:00:00+08:00")
    after = app.run()
    assert after["state"] == "COMPLETE" and after["strategy_four"]["state"] == "FROZEN", after
    assert book.get_plan(ACCOUNT, target_session=N) == frozen
    assert book.fills(ACCOUNT)["total"] == 1
    assert book.daily_statement(ACCOUNT, N)["valuation_status"] == "FINAL"
    sell = book.get_plan(ACCOUNT, target_session="2026-11-24")
    assert sell["orders"][0]["reason"] == "MAJOR_RISK"
    assert app.run()["strategy_four"]["reason"] == "FROZEN_PLAN_EXISTS"
    assert book.fills(ACCOUNT)["total"] == 1
    html = app.settings.report.read_text()
    assert "已确认重大风险" in html and "风险公告 · 2026-11-23" in html

    output = build_status(settings, now=clock[0], scheduler_info={})
    assert output["strategy_four"]["state"] == "COMPLETE", output["strategy_four"]
    assert {row["account_id"] for row in output["accounts"]} == {"S1", "S1-LT", "LLM", ACCOUNT}
    assert "原计划已冻结" in render_home(output)

    snapshot = {p: p.read_bytes() for p in (settings.root / "data").rglob("*") if p.is_file()}
    value = shutdown.build_status(settings, clock[0])
    assert value["strategy_four"]["ready"], value
    assert value["primary_state"] != "READY"
    assert snapshot == {
        p: p.read_bytes() for p in (settings.root / "data").rglob("*") if p.is_file()
    }


def test_primary_wait_and_stage_time_are_separate(env, monkeypatch):
    settings, _, _, app, _ = new_workflow(env, monkeypatch)
    enable(settings, seconds=81)
    app.deadline = 1300
    samples = iter([1000, 1002, 1004])
    monkeypatch.setattr(
        "china_stock_sim.application.workflow_strategy_four.monotonic", lambda: next(samples)
    )
    monkeypatch.setattr("china_stock_sim.application.workflow.monotonic", lambda: 1000)
    seen = []

    def work(service, *_a):
        seen.append(service.deadline)
        raise RuntimeError("simulated optional failure")

    monkeypatch.setattr("china_stock_sim.application.workflow_strategy_four._work", work)
    primary = {"state": "PARTIAL", "session": D, "target_session": N}
    blocked = optional_round(app, primary, False)
    assert blocked["reason"] == "S4_PRIMARY_WORK_PENDING" and not seen
    samples = iter([1000, 1004])
    complete = {**primary, "state": "COMPLETE"}
    failed = optional_round(app, complete, True)
    assert failed["state"] == "FAILED" and seen == [1081] and app.deadline == 1300


def test_original_triplet_ready_even_when_opted_in_s4_missing(ready_book):
    settings = ready_book.settings
    assert shutdown.build_status(settings, LEGACY_NOW)["state"] == "READY"
    enable(settings)
    result = shutdown.build_status(settings, LEGACY_NOW)
    assert result["primary_state"] == "READY" and result["state"] == "BLOCKED", result
    assert all(row["ready"] for row in result["accounts"])
    assert not result["strategy_four"]["ready"]
    assert result["strategy_four"]["reasons"][0]["code"] == "ACCOUNT_MISSING"


def test_disclosure_write_watermark_applies_only_to_s4(env):
    from china_stock_sim.readiness.probe import market_version

    settings, repo, _, _, _ = env
    later = datetime.fromisoformat(NOW) + timedelta(minutes=5)
    version = market_version(settings, later, separate_disclosures=True)
    stamp = later.isoformat()
    repo.put(
        "disclosure",
        [
            {
                "code": "SH600491",
                "date": N,
                "document_id": "fixture:watermark",
                "available_at": stamp,
            }
        ],
        {"provider": "fixture", "fetched_at": stamp},
    )
    after = market_version(settings, later, separate_disclosures=True)
    assert after["generation"] > version["generation"] and after["latest_at"] == later
    assert after["primary_latest_at"] == version["primary_latest_at"]


@pytest.mark.parametrize(
    ("at", "collects", "expected"),
    [
        (NOW, True, "FROZEN"),
        (N + "T08:59:40+08:00", False, "WAITING_INPUT"),
        (N + "T09:00:00+08:00", False, "MISSED_CUTOFF"),
    ],
)
def test_collection_and_publish_respect_actual_cutoff_and_shared_budget(
    env, monkeypatch, at, collects, expected
):
    settings, _, book, app, clock = new_workflow(env, monkeypatch)
    enable(settings, seconds=92)
    clock[0] = datetime.fromisoformat(at)
    settings.raw["market"]["enabled"] = True
    seen = []

    class Collector:
        def __init__(self, root, *, clock):
            assert root == settings.root and clock() == datetime.fromisoformat(at)

        def run(self, **kwargs):
            seen.append(kwargs)
            return {
                "state": "PARTIAL",
                "reason": "TARGET_BUDGET_EXHAUSTED",
                "directories_complete": 2,
                "directories_required": 4,
                "round": {"directories": 7, "pdf_count": 2},
                "reused_market_update": {"requests": 3},
            }

    monkeypatch.setattr(
        "china_stock_sim.application.workflow_strategy_four.DisclosureCollector", Collector
    )
    # The earlier legacy collection has its own contract and is outside this call.
    app.deadline = monotonic() + 1000
    primary = {"state": "COMPLETE", "session": D, "target_session": N}
    result = optional_round(app, primary, True)
    assert result["state"] == expected, result
    assert bool(seen) is collects
    if collects:
        request = seen[0]
        assert 31 <= request["budget_seconds"] <= 92
        assert 0 < request["monotonic_deadline"] - monotonic() <= 92
        assert request["download"] and request["download_market"]
        assert request["open_entries"] == ()
        assert result["collection_reason"] == "TARGET_BUDGET_EXHAUSTED"
        assert result["remaining_batches"] == 0
        assert result["requests_this_run"] == 12 and result["directories_complete"] == 2
        assert optional_round(app, primary, True)["reason"] == "FROZEN_PLAN_EXISTS"
        assert len(seen) == 1
    if at.endswith("09:00:00+08:00"):
        assert not book.get_plan_header(ACCOUNT, target_session=N)
        assert book.no_plan_status(ACCOUNT, N)["reason"] == "MISSED_CUTOFF"


def test_failed_optional_step_keeps_core_complete_and_is_journaled(env, monkeypatch):
    settings, _, _, app, _ = new_workflow(env, monkeypatch)
    enable(settings)

    def fail(*_a):
        raise RuntimeError("private details should stay out of workflow JSON")

    monkeypatch.setattr("china_stock_sim.application.workflow_strategy_four._work", fail)
    result = app.run()
    assert result["state"] == "COMPLETE"
    assert result["strategy_four"]["state"] == "FAILED"
    assert "private details" not in str(result)
    current = WorkflowJournal(settings).read_current()
    row = current["runs"][current["current"]]["attempts"][-1]
    assert row["state"] == "COMPLETE"
    phase = row["phases"][-1]
    assert phase["phase"] == "strategy_four" and phase["state"] == "FAILED"


def test_existing_static_bundle_exports_only_s4_summary(env, monkeypatch):
    bundle_module = pytest.importorskip("china_stock_sim.publishing.bundle")
    settings, _, _, app, clock = new_workflow(env, monkeypatch)
    enable(settings)
    assert app.run()["strategy_four"]["state"] == "FROZEN"
    assert app.run()["strategy_four"]["state"] == "FROZEN"
    status = build_status(settings, now=clock[0], scheduler_info={})
    bundle = bundle_module.build_bundle(settings.root, status=status, published_at=clock[0])
    bundle_module.validate_bundle(bundle)
    assert "策略四" in bundle.files["index.html"].decode()
    trade = bundle.files["trading.html"].decode()
    assert "同期间业绩上修" in trade
    for contents in bundle.files.values():
        assert b"source_excerpt" not in contents
        assert b"catalog_observation_id" not in contents
        assert b"%PDF" not in contents


def test_original_three_real_plans_reports_and_backup_precede_optional_failure(
    strategy_world, monkeypatch
):
    from execution_fixtures import FIRST
    from test_workflow_application import application

    book, app, model = application(strategy_world)
    created = book.create_account(
        {"account_id": ACCOUNT, "strategy_id": "S4", "initial_cash_fen": 5000000},
        operation_id="create-s4-workflow",
    )
    assert created["state"] == "APPLIED"
    enabled = book.activate_simulation(
        ACCOUNT,
        {"target_session": FIRST},
        operation_id="activate-s4-workflow",
        expected_revision=created["account_revision"],
    )
    assert enabled["state"] == "APPLIED"
    enable(book.settings)
    seen = []

    def fail(workflow, account, primary, download):
        assert account == ACCOUNT and primary["state"] == "COMPLETE" and not download
        assert workflow.settings.report.is_file()
        assert list((book.root / "data/backups/ledger").glob("daily-*"))
        plans = [
            book.get_plan_header(name, target_session=FIRST) for name in ("S1", "S1-LT", "LLM")
        ]
        assert all(plans) and len(model.calls) == 1
        seen.extend(plan["plan_id"] for plan in plans)
        raise RuntimeError("controlled optional failure after legacy commit")

    monkeypatch.setattr("china_stock_sim.application.workflow_strategy_four._work", fail)
    outcome = app.run()
    assert len(seen) == 3, outcome
    assert outcome["state"] == "COMPLETE" and outcome["strategy_four"]["state"] == "FAILED"
    assert book.get_plan_header(ACCOUNT, target_session=FIRST) is None


@pytest.mark.parametrize("resources", [False, True])
def test_exhausted_flat_wait_skips_assembly_until_exact_proof_arrives(env, monkeypatch, resources):
    from test_strategy_four_application import complete

    from china_stock_sim.application.strategy_four import StrategyFourApplication
    from china_stock_sim.application.workflow_strategy_four import _plan
    from china_stock_sim.market.disclosure_collect import save_state

    settings, repo, market, book, clock = env
    enable(settings)
    app = WorkflowApplication(settings, market=market, ledger=book, clock=clock, test_mode=True)
    app.scheduled = True
    app.deadline = monotonic() + 90
    settings.raw["market"]["enabled"] = True
    with repo.connection(write=True) as db:
        db.execute("DELETE FROM observations WHERE kind='disclosure_coverage' AND code='SZ' AND session='2026-11-22'")
    path = settings.root/"data/state/disclosures"/f"target-{N}.json"
    save_state(path, {"as_of": D, "target": N, "status": "PARTIAL", "seconds": 90,
                      "batches": 2, "last_result": {}, **({"quota_contract": "TARGET_RESOURCES",
                       "directories": 128, "pdf_count": 0, "pdf_bytes": 0} if resources else {})})
    calls = []
    publish = StrategyFourApplication.publish
    def counted(self, *args, **kwargs):
        calls.append(1)
        return publish(self, *args, **kwargs)
    monkeypatch.setattr(StrategyFourApplication, "publish", counted)
    for _ in range(31):
        result = _plan(app, ACCOUNT, D, N, True)
        assert result["state"] == "WAITING_INPUT" and result["missing_windows"] == [{"market":"SZ","date":"2026-11-22"}]
    assert len(calls) == 1
    key = f"s4-coverage:{ACCOUNT}:{N}"
    for broken in ({"idle_account": {"prior_target": "invalid"}}, {"observed": "broken-time"}):
        previous = app.journal.get_task(key)["result"]
        app.journal.save_task(key, now=app._now(), state="WAITING", result={**previous, **broken})
        assert _plan(app, ACCOUNT, D, N, True)["state"] == "WAITING_INPUT"
    assert len(calls) == 3
    complete(repo, "SZ", "2026-11-18", "2026-11-22", ())
    assert _plan(app, ACCOUNT, D, N, True)["state"] == "FROZEN" and len(calls) == 4


def test_scheduled_optional_can_run_after_capture_before_seal(strategy_world, monkeypatch):
    from execution_fixtures import FIRST
    from test_workflow_application import application

    book, app, model = application(strategy_world)
    app.settings.raw["schedule"]["enabled"] = True
    created = book.create_account({"account_id": ACCOUNT, "strategy_id": "S4", "initial_cash_fen": 5000000},
                                  operation_id="combined-create")
    book.activate_simulation(ACCOUNT, {"target_session": FIRST}, operation_id="combined-activate",
                             expected_revision=created["account_revision"])
    enable(book.settings)
    seen = []
    def optional(workflow, account, primary, download):
        pending = book.pending_workflow_backups()
        seen.extend(pending)
        return {"state": "WAITING_INPUT", "reason": "DISCOVERY_COVERAGE_PENDING"}
    monkeypatch.setattr("china_stock_sim.application.workflow_strategy_four._work", optional)
    result = app.run(scheduled=True)
    assert result["state"] == "PARTIAL" and len(model.calls) == 1, result
    assert book.settings.report.is_file()
    assert ACCOUNT in book.settings.report.read_text() and 'data-plan-status="PENDING"' in book.settings.report.read_text()
    assert all(book.get_plan_header(a, target_session=FIRST) for a in ("S1", "S1-LT", "LLM"))
    assert len(seen) == 1 and book.verify_backup(seen[0]["backup_id"])["state"] == "READY", result
    assert not book.pending_workflow_backups()


def test_daytime_prewarm_uses_closed_dates_and_separate_allowance(env, monkeypatch):
    from test_disclosure_data import body, fake_source

    from china_stock_sim.application.workflow_strategy_four import _daytime_prewarm
    from china_stock_sim.market.disclosure_collect import DisclosureCollector

    settings, _, market, book, _ = env
    enable(settings)
    stamp = datetime.fromisoformat("2026-11-23T12:00:00+08:00")
    app = WorkflowApplication(settings, market=market, ledger=book, clock=lambda: stamp, test_mode=True)
    app.scheduled = True
    app.deadline = monotonic() + 120
    settings.raw["market"]["enabled"] = True
    calls = []
    def factory(root, *, clock):
        def fetch(*args, **kwargs):
            raw, _, url = fake_source(lambda *_: body([], 0), calls)(*args, **kwargs)
            return raw, stamp.isoformat(), url
        return DisclosureCollector(root, clock=clock, transport=fetch, sleeper=lambda n: None)
    monkeypatch.setattr("china_stock_sim.application.workflow_strategy_four.DisclosureCollector", factory)
    assert _daytime_prewarm(app, D)["prewarm_requests"] > 0
    _daytime_prewarm(app, D)
    assert calls and all(kind != "pdf" for kind, _ in calls)
    assert all(params["seDate"].split("~")[-1] < "2026-11-23" for _, params in calls)
    total = len(calls)
    assert _daytime_prewarm(app, D)["prewarm_requests"] == 0 and len(calls) == total
    assert not list((settings.root/"data/state/disclosures").glob("target-*"))


def test_prewarm_finishes_before_s4_review_and_skips_partial_primary(env, monkeypatch):
    settings, _, _, app, _ = new_workflow(env, monkeypatch)
    enable(settings)
    app.deadline = monotonic() + 120
    order = []
    module = "china_stock_sim.application.workflow_strategy_four."
    monkeypatch.setattr(module + "_daytime_prewarm", lambda *_: order.append("new facts") or {"prewarm_state": "COMPLETE"})
    monkeypatch.setattr(module + "_work", lambda *_: order.append("review") or {"state": "FROZEN"})
    primary = {"state": "PARTIAL", "session": D, "target_session": N}
    assert optional_round(app, primary, True)["state"] == "SKIPPED" and not order
    assert optional_round(app, {**primary, "state": "COMPLETE"}, True)["prewarm_state"] == "COMPLETE"
    assert order == ["new facts", "review"]


def test_single_failed_primary_keeps_its_peers_and_protected_s4_opportunity(strategy_world,monkeypatch):
    from execution_fixtures import FIRST
    from test_workflow_application import application

    book,app,_=application(strategy_world)
    app.settings.raw['schedule']['enabled']=True
    created=book.create_account({'account_id':ACCOUNT,'strategy_id':'S4','initial_cash_fen':5000000},
                                operation_id='independent-create')
    book.activate_simulation(ACCOUNT,{'target_session':FIRST},operation_id='independent-activate',
                             expected_revision=created['account_revision'])
    enable(book.settings)
    plan=app._plan
    def one_failed(account,schedule):
        if account=='S1':
            raise ValueError('isolated failure in S1')
        return plan(account,schedule)
    monkeypatch.setattr(app,'_plan',one_failed)
    admitted=[]
    def own_work(workflow,account,primary,download):
        assert account==ACCOUNT and not book.get_plan_header('S1',target_session=FIRST)
        capture=book.pending_workflow_backups()
        assert capture
        admitted.append(capture[0]['backup_id'])
        return {'state':'WAITING_INPUT','reason':'DISCOVERY_COVERAGE_PENDING'}
    monkeypatch.setattr('china_stock_sim.application.workflow_strategy_four._work',own_work)
    result=app.run(scheduled=True)
    assert result['state']=='PARTIAL' and admitted
    assert all(book.get_plan_header(a,target_session=FIRST) for a in ('S1-LT','LLM'))


def test_s4_own_settlement_precedes_persisted_disclosure_wait(env,monkeypatch):
    from china_stock_sim.application import workflow_strategy_four as s4
    settings,_,_,app,_=new_workflow(env,monkeypatch)
    enable(settings)
    app.scheduled=True
    app.deadline=monotonic()+120
    events=[]
    monkeypatch.setattr(app,'_schedule',lambda:{'state':'READY','completed_session':D,'planning_target':N})
    monkeypatch.setattr(app,'_refresh_inputs',lambda *a:{'state':'COMPLETE'})
    due=[D]
    monkeypatch.setattr(app,'_due',lambda *a:list(due))
    def settle(*args):
        events.append('settled')
        due.clear()
        return {'state':'COMPLETE'}
    monkeypatch.setattr(s4,'_settle',settle)
    monkeypatch.setattr(s4,'current_wait',lambda *a: {'state':'WAITING_INPUT','reason':'DISCOVERY_COVERAGE_PENDING'})
    app.ledger.revision_state=lambda _:{'simulation_start_session':D}
    app.ledger.get_account_policy=lambda *a:{'policy':{'strategy_id':'S4'}}
    result=s4._work(app,ACCOUNT,{'session':D,'target_session':N},True)
    assert events==['settled'] and result['reason']=='DISCOVERY_COVERAGE_PENDING'


@pytest.mark.parametrize("cooldown, expected", [(True, 1), (False, 2)])
def test_preflight_continues_once_within_budget_and_respects_backoff(env, monkeypatch, cooldown, expected):
    from china_stock_sim.application import workflow_strategy_four as s4
    settings, _, market, book, clock = env
    enable(settings)
    app = WorkflowApplication(settings, market=market, ledger=book, clock=clock, test_mode=True)
    app.scheduled = True
    app.deadline = monotonic() + 90
    settings.raw["market"]["enabled"] = True
    calls = []
    def collect(workflow, account, day, target, seconds):
        calls.append(seconds)
        return dict(collection_state="PARTIAL", advanced=True, requests_this_run=2,
                    blocker="DOCUMENT_PENDING", source_cooldowns={"sse": N} if cooldown else {})
    monkeypatch.setattr(s4, "_collect", collect)
    monkeypatch.setattr(s4.StrategyFourApplication, "publish",
                        lambda *a, **kw: {"state": "WAITING_INPUT", "reasons": []})
    result = s4._plan(app, ACCOUNT, D, N, True)
    assert len(calls) == expected and calls[-1] <= calls[0] <= 90
    assert result["requests_this_run"] == 2 * expected
