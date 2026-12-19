import json
from datetime import datetime, timedelta

import pytest

from china_stock_sim.config import local_path
from china_stock_sim.market.disclosure_catalog import classify, normal_page
from china_stock_sim.market.disclosure_collect import DisclosureCollector
from china_stock_sim.market.disclosure_store import DisclosureStore
from china_stock_sim.market.disclosure_text import extract
from china_stock_sim.market.providers.disclosures import attachment
from china_stock_sim.market.providers.http import HTTPProviderError
from china_stock_sim.market.repository import MarketRepository

NOW = "2026-11-22T21:00:00+08:00"
DAY = "2026-11-20"
TARGET = "2026-11-23"
CASE = dict(as_of=DAY, target=TARGET, download=True, download_market=False)
CODE = "SZ002466"


@pytest.fixture
def root(tmp_path):
    repo = MarketRepository(tmp_path)
    repo.put("calendar", [{"date": f"2026-11-{d}", "is_trading_day": str(int(d not in (21, 22)))}
                          for d in range(17, 25)],
             {"provider": "fixture", "fetched_at": "2026-11-17T08:00:00+08:00"})
    return tmp_path


def row(day, identity=1, *, sse=False, title="2026年前三季度业绩预增公告"):
    date_time = datetime.fromisoformat(day + "T00:00:00+08:00")
    return {"announcementId": str(identity), "secCode": "600491" if sse else "002466",
            "orgId": "gssh0600491" if sse else "9900008704", "announcementTitle": title,
            "announcementTime": int(date_time.timestamp()*1000),
            "adjunctUrl": f"finalpage/{day}/{identity}.pdf",
            "pageColumn": "SHZB" if sse else "SZZB", "associateAnnouncement": None}


def body(rows, total, page=1):
    return {"announcements": rows or None, "hasMore": total > page*30,
            "totalRecordNum": total, "totalAnnouncement": total}


def fake_source(dispatch, calls):
    def fetch(kind, params, timeout, *, max_bytes=None):
        calls.append((kind, params))
        result = dispatch(kind, params)
        return (result if isinstance(result, bytes) else json.dumps(result).encode(),
                NOW, "https://www.cninfo.com.cn/")
    return fetch


def collector(root, transport, **kwargs):
    return DisclosureCollector(root, transport=transport, clock=lambda: datetime.fromisoformat(NOW),
                               sleeper=lambda t: None, **kwargs)


def requested_day(params):
    return params["seDate"].split("~")[-1]


def make_market_case(kind, params):
    if kind == "issuers":
        return {"stockList": [{"code": "002466", "orgId": "9900008704"}]}
    if kind == "pdf":
        return b"%PDF-test"
    day = requested_day(params)
    if params["column"] == "szse" and (day == DAY or params["stock"]):
        return body([row(DAY)], 1)
    return body([], 0)


def test_read_only_uninitialized(tmp_path):
    x = collector(tmp_path, lambda *a, **kw: pytest.fail("network"))
    assert x.run(as_of=DAY, target=TARGET)["state"] == "READ_ONLY"
    warm = x.prewarm(start=DAY, end=DAY, market="SH")
    assert warm["state"] == "READ_ONLY"
    assert warm["missing_windows"] == [{"market": "SH", "date": DAY}]
    assert not x.store.query(market="SZ", start=DAY, end=DAY).ready
    assert list(tmp_path.iterdir()) == []


def test_prewarm_accepts_only_closed_bounded_windows(tmp_path):
    c = collector(tmp_path, lambda *a, **kw: pytest.fail("network"))
    for start, end in ((DAY, "2026-11-22"), ("2026-11-10", DAY), ("2026-11-21", DAY)):
        with pytest.raises(ValueError, match="最多10个自然日"):
            c.prewarm(start=start, end=end, download=True)
    assert not list(tmp_path.iterdir())


def test_prewarm_reuses_closed_proofs_without_altering_nightly_quota(root):
    calls = []
    source = fake_source(lambda *_: body([], 0), calls)
    c = collector(root, source)
    opts = dict(start="2026-11-18", end="2026-11-21")
    warm = c.prewarm(**opts, download=True)
    assert warm["state"] == "COMPLETE"
    assert warm["directories_complete"] == 8 and warm["round"]["directories"] == 16
    assert warm["round"]["pdf_count"] == 0
    state = local_path(root, "data/state/disclosures")
    receipt = state/"prewarm-2026-11-22.json"
    assert receipt.is_file() and not list(state.glob("target-*"))
    original = receipt.read_bytes()
    assert c.prewarm(**opts, download=True)["state"] == "UNCHANGED"
    assert original == receipt.read_bytes() and len(calls) == 16
    final = c.run(**CASE)
    assert final["state"] == "COMPLETE"
    assert final["directories_complete"] == 10 and final["directories_reused"] == 8
    assert final["round"]["directories"] == 4 and final["batches"] == 1
    assert all(requested_day(params) == "2026-11-22" for _, params in calls[16:])
    assert receipt.read_bytes() == original
    result = c.store.query(market="SH", start=DAY, end=DAY, cutoff="2026-11-21T23:59:59+08:00")
    assert result.state == "WAITING_DATA"


def test_prewarm_rechecks_intraday_coverage_and_keeps_both_as_of_versions(root):
    source = fake_source(lambda *_: body([], 0), [])
    collector(root, source).run(**CASE)
    target = local_path(root, f"data/state/disclosures/target-{TARGET}.json")
    target_before = target.read_bytes()
    code, day = "SH", "2026-11-22"
    original = DisclosureStore(root).coverage(code, day, day, NOW)
    later = "2026-11-23T11:00:00+08:00"
    calls = []

    def retrieve(kind, params, timeout, *, max_bytes=None):
        calls.append(params)
        return json.dumps(body([], 0)).encode(), later, "https://www.cninfo.com.cn/"

    c = DisclosureCollector(root, transport=retrieve, clock=lambda: datetime.fromisoformat(later),
                            sleeper=lambda _: None)
    opts = dict(start=day, end=day, market=code)
    assert c.prewarm(**opts)["directories_complete"] == 0
    updated = c.prewarm(**opts, download=True)
    assert updated["state"] == "COMPLETE" and len(calls) == 2
    replacement = c.store.coverage(code, day, day, later)
    assert original["id"] != replacement["id"]
    assert c.store.coverage(code, day, day, NOW)["id"] == original["id"]
    assert target.read_bytes() == target_before


def test_prewarm_dense_scope_resumes_and_uses_one_daily_quota(root):
    calls = []
    day = "2026-11-18"

    def dispatch(kind, params):
        total, page = 2006, params["pageNum"]
        if params["column"] != "sse":
            return body([], 0)
        entries = [row(day, i, sse=True, title="例行事项")
                   for i in range((page-1)*30+1, min(total, page*30)+1)]
        return body(entries, total, page)

    transport = fake_source(dispatch, calls)
    opts = dict(start=day, end=day, market="SH", download=True)
    first = collector(root, transport).prewarm(**opts)
    assert first["state"] == "PARTIAL" and first["round"]["directories"] == 64
    assert first["missing_windows"] == [{"market": "SH", "date": day}]
    second = collector(root, transport).prewarm(**opts)
    assert second["state"] == "COMPLETE" and len(calls) == 70
    assert second["batches"] == 2 and second["round"]["directories"] == 6
    other = collector(root, transport).prewarm(**{**opts, "market": "SZ"})
    assert other["state"] == "COMPLETE" and len(calls) == 72
    assert collector(root, transport).prewarm(**opts)["state"] == "UNCHANGED"


def test_prewarm_yields_to_market_writer_and_keeps_saved_pages(root):
    calls = []
    transport = fake_source(lambda *_: body([], 0), calls)
    opts = dict(start=DAY, end=DAY, download=True)
    with MarketRepository(root).writer():
        blocked = collector(root, transport).prewarm(**opts)
    assert blocked["state"] == "PARTIAL" and len(blocked["missing_windows"]) == 2
    assert blocked["issues"][0]["kind"] == "MARKET_WRITER_BUSY"
    assert len(calls) == 2
    assert collector(root, transport).prewarm(**opts)["state"] == "COMPLETE"


def test_b_shares_are_counted_in_directory_proof_but_not_a_share_facts(root):
    calls = []

    def dispatch(kind, params):
        rows = [row(DAY, 1), {**row(DAY, 2), "secCode": "200992"},
                {**row(DAY, 3), "secCode": "201872"}]
        return body(rows, len(rows))

    fetched = fake_source(dispatch, calls)
    c = collector(root, fetched)
    result = c.prewarm(start=DAY, end=DAY, market="SZ", download=True)
    assert result["state"] == "COMPLETE"
    data = c.store.query(market="SZ", start=DAY, end=DAY, cutoff=NOW)
    assert data.data["coverage"][0]["source_rows"] == 3
    assert data.data["coverage"][0]["in_scope_rows"] == 1
    assert [notice["code"] for notice in data.data["notices"]] == [CODE]
    invalid = [{**row(DAY), "secCode": "999999"}]
    with pytest.raises(ValueError, match="非主板证券"):
        normal_page(body(invalid, 1), "cninfo", "SZ", DAY, DAY, 1)


def test_holdings_pdf_provenance_and_before_cutoff(root):
    calls = []
    c = collector(root, fake_source(make_market_case, calls),
                  parser=lambda raw, timeout: ["归属于上市公司股东的净利润 盈利 5000万元至6000万元"])
    result = c.run(**CASE, holdings=(CODE,))
    assert result["state"] == "COMPLETE", result
    assert calls[0][0] == "issuers" and calls[1][1]["stock"].startswith("002466,")
    assert result["round"]["pdf_count"] == 1
    assert collector(root, lambda *a, **kw: pytest.fail("network")).run(
        **CASE, holdings=(CODE,))["state"] == "UNCHANGED"
    store = DisclosureStore(root)
    facts = store.query(market="SZ", start=DAY, end=DAY, cutoff=NOW)
    assert facts.ready
    doc = facts.data["notices"][0]["document"]
    assert doc["fields"]["net_profit"]["lower"] == "50000000"
    earlier = (datetime.fromisoformat(NOW)-timedelta(seconds=1)).isoformat()
    old = store.query(market="SZ", start=DAY, end=DAY, cutoff=earlier)
    assert old.state == "WAITING_DATA" and not old.data["notices"]
    from china_stock_sim.market.evidence import evidence_manifest

    closure = evidence_manifest(store.repo, [], observation_ids=facts.observation_ids)
    pdf_file = doc["pdf"]["_evidence_ref"]["path"]
    assert any(row["path"] == pdf_file for row in closure["files"])
    path = local_path(root, pdf_file)
    path.chmod(0o600)
    path.write_bytes(b"invalid")
    assert store.query(market="SZ", start=DAY, end=DAY, cutoff=NOW).state == "CORRUPT"


def test_same_document_issue_skips_both_modes_and_keeps_midnight_budget(root):
    from china_stock_sim.market.disclosure_collect import save_state, state_value
    from china_stock_sim.market.disclosure_text import EXTRACTOR_VERSION
    from china_stock_sim.market.storage import digest

    # Persist the complete directory receipts claimed by the historical state.
    # An extractor change rechecks these physical facts before allocating work.
    bootstrap = collector(root, fake_source(lambda kind, params: body([], 0), []))
    assert bootstrap.run(**CASE)["state"] == "COMPLETE"
    c = collector(root, lambda *a, **kw: pytest.fail("network"))
    path = root / "data/state/disclosures" / f"target-{TARGET}.json"
    scope = {"priority": [], "holding_since": "2026-11-18", "download_market": True,
             "pending_ranges_sha256": digest([])}
    state = {"target": TARGET, "as_of": DAY, "quota_contract": "TARGET_RESOURCES",
             "end": "2026-11-22", "scope": scope, "batches": 4, "seconds": 465,
             "status": "PARTIAL", "directories": 12, "pdf_count": 1, "pdf_bytes": 0,
             "attachments": {}, "candidates": {CODE: "saved"}, "completed": {},
             "discovery_identity": state_value(path, {})["discovery_identity"],
             "last_result": {"state": "PARTIAL", "missing_windows": [],
                             "reused_market_update": {"state": "COMPLETE"},
                             "issues": [{"kind": "DOCUMENT_FIELDS_PENDING"}]}}
    save_state(path, state)
    for with_market in (False, True):
        result = c.run(**{**CASE, "download_market": with_market}, holding_since="2026-11-18")
        assert result["reason"] == "WAIT_FOR_NEW_DISCLOSURE_OR_DATE"
        assert state_value(path, {})["batches"] == 4
    state["discovery_identity"] = digest([EXTRACTOR_VERSION, []])
    save_state(path, state)
    result = c.run(**CASE, holding_since="2026-11-18")
    assert result["reason"] == "WAIT_FOR_MIDNIGHT_WINDOWS"
    assert state_value(path, {})["seconds"] == 465


def test_dense_directory_continues_but_never_restarts_budget(root):
    calls = []
    def dispatch(kind, params):
        day = requested_day(params)
        if day != "2026-11-22" or params["column"] != "sse":
            return body([], 0)
        total, page = 2006, params["pageNum"]
        entries = [row(day, i, sse=True, title="分支例行事项")
                   for i in range((page-1)*30+1, min(total, page*30)+1)]
        return body(entries, total, page)
    transport = fake_source(dispatch, calls)
    one = collector(root, transport).run(**CASE)
    assert one["state"] == "PARTIAL" and one["round"]["directories"] == 64
    assert not DisclosureStore(root).query(market="SH", start="2026-11-22",
                                           end="2026-11-22").ready
    two = collector(root, transport).run(**CASE)
    assert two["state"] == "COMPLETE", two
    pages = [p["pageNum"] for _, p in calls if requested_day(p) == "2026-11-22"
             and p["column"] == "sse"]
    assert len(pages) == 70 and len(calls) <= 128
    assert pages.count(2) == 1 and pages.count(1) == 3 and pages.count(67) == 2
    assert collector(root, lambda *a, **kw: pytest.fail("new request")).run(
        **CASE)["state"] == "UNCHANGED"


def test_explicit_recovery_keeps_prior_usage_and_only_runs_once(root):
    day = "2026-11-19"
    calls = []

    def unavailable(kind, params):
        if kind != "cninfo" or requested_day(params) == day:
            raise ValueError("fixture timeout")
        return body([], 0)

    from china_stock_sim.market.disclosure_collect import save_state
    # A target created by the previous release must retain its original contract.
    save_state(root / "data/state/disclosures" / f"target-{TARGET}.json",
               {"target": TARGET, "as_of": DAY, "batches": 0, "seconds": 0,
                "directories": 0, "pdf_count": 0, "pdf_bytes": 0, "attachments": {},
                "candidates": {}, "completed": {}, "status": None})
    for expected in (1, 2):
        before = collector(root, fake_source(unavailable, calls)).run(**CASE)
        assert before["state"] == "PARTIAL" and before["batches"] == expected
    assert before["missing_windows"] == [{"market": market, "date": day} for market in ("SH", "SZ")]
    disabled = collector(root, lambda *a, **kw: pytest.fail("implicit recovery"))
    assert disabled.run(**CASE)["reason"] == "TARGET_BUDGET_EXHAUSTED"
    calls.clear()
    recovered = collector(root, fake_source(lambda kind, params: body([], 0), calls)).run(
        **CASE, recover_historical_gaps=True)
    assert recovered["state"] == "COMPLETE" and recovered["batches"] == 3
    assert recovered["historical_gap_recovery"] is True
    assert {requested_day(params) for _, params in calls} == {day}
    assert disabled.run(**CASE, recover_historical_gaps=True)["state"] == "UNCHANGED"


def test_preparation_time_does_not_renew_the_workflow_budget(root, monkeypatch):
    ticks = [100]
    c = collector(root, lambda *a, **kw: pytest.fail("no time left for a request"),
                  monotonic=lambda: ticks[0])
    calendar = c.market.calendar_operation

    def slow_calendar(*args, **kwargs):
        ticks[0] += 6
        return calendar(*args, **kwargs)

    monkeypatch.setattr(c.market, "calendar_operation", slow_calendar)
    result = c.run(**CASE, budget_seconds=40, monotonic_deadline=140)
    assert result["state"] == "PARTIAL" and result["reason"] == "DECISION_RESERVE"
    assert not (c.state_dir / f"target-{TARGET}.json").exists()


def test_market_lock_never_held_while_fetching(root):
    repo = MarketRepository(root)
    def dispatch(kind, params):
        with repo.writer():
            return make_market_case(kind, params)
    c = collector(root, fake_source(dispatch, []), parser=lambda raw, t: ["正文"])
    assert c.run(**CASE, holdings=(CODE,))["round"]["directories"] > 0


def test_shared_writer_busy_leaves_resumable_pages_without_coverage(root):
    calls = []
    fetch = fake_source(lambda kind, params: body([], 0), calls)
    repo = MarketRepository(root)
    with repo.writer():
        first = collector(root, fetch).run(**CASE)
    assert first["state"] == "PARTIAL"
    assert not repo.select("disclosure_coverage")
    assert all(issue["kind"] == "MARKET_WRITER_BUSY" for issue in first["issues"])
    second = collector(root, fetch).run(**CASE)
    assert second["state"] == "COMPLETE"
    assert repo.select("disclosure_coverage")


def test_bad_window_has_no_coverage_proof(root):
    def dispatch(kind, params):
        if kind != "cninfo":
            raise HTTPProviderError("unsupported", category="FORMAT")
        day = requested_day(params)
        if params["column"] == "sse":
            return body([], 0)
        page = params["pageNum"]
        ids = list(range(30)) if page == 1 else [1]
        return body([row(day, i) for i in ids], 31, page)
    c = collector(root, fake_source(dispatch, []))
    result = c.run(**CASE)
    assert result["state"] == "PARTIAL"
    assert DisclosureStore(root).query(market="SZ", start=DAY, end=DAY).state == "WAITING_DATA"
    assert any("重复" in x.get("primary", "") for x in result["issues"])


def test_restart_counts_failure_and_cutoff_never_downloads(root):
    calls = []
    def dispatch(kind, params):
        raise HTTPProviderError("network", retryable=True)
    c = collector(root, fake_source(dispatch, calls))
    assert c.run(**CASE)["state"] == "PARTIAL"
    total = len(calls)
    assert total == 3
    assert collector(root, fake_source(dispatch, calls)).run(**CASE)["reason"] == "SOURCE_COOLDOWN"
    assert len(calls) == total
    late = DisclosureCollector(root, transport=lambda *a, **kw: pytest.fail("network"),
                               clock=lambda: datetime.fromisoformat(TARGET+"T09:00:00+08:00"))
    assert late.run(**CASE)["state"] == "MISSED_CUTOFF"
    assert late.run(**CASE, frozen=True)["reason"] == "TARGET_ALREADY_FROZEN"


def test_revisions_are_append_only_when_source_reuses_identity(root):
    store = DisclosureStore(root)
    def commit(title, fetched, stamp):
        a = normal_page(body([row(DAY, title=title)], 1), "cninfo", "SZ", DAY, DAY, 1)
        from china_stock_sim.market.disclosure_catalog import page_params
        record = {"provider": "cninfo", "fetched_at": fetched, "params": page_params("cninfo", "SZ", DAY, DAY, 1),
                  "raw_text": json.dumps(body([row(DAY, title=title)], 1)), "page_signature": a["signature"]}
        raw = store.repo.save_raw(record)
        check = store.repo.save_raw({**record, "fetched_at": stamp})
        store.publish_catalog("SZ", DAY, DAY, [raw], [a], [check], source="cninfo",
                              fetched_at=fetched, available_at=stamp)
    commit("2026年前三季度业绩预增公告", NOW, "2026-11-22T21:00:02+08:00")
    assert not store.query(market="SZ", start=DAY, end=DAY, cutoff=NOW).ready
    old = store.query(market="SZ", start=DAY, end=DAY, cutoff="2026-11-22T21:00:03+08:00")
    commit("2026年前三季度业绩预告更正", "2026-11-22T21:10:00+08:00",
           "2026-11-22T21:10:02+08:00")
    new = store.query(market="SZ", start=DAY, end=DAY, cutoff="2026-11-22T21:20:00+08:00")
    assert old.data["notices"][0]["category"] == "FORECAST"
    assert new.data["notices"][0]["category"] == "CORRECTION"
    assert new.data["notices"][0]["revises_observation_id"] ==         old.data["notices"][0]["observation_id"]


def test_classification_and_parser_scopes():
    assert classify("2026年前三季度业绩预增公告")=="FORECAST"
    assert classify("2026年三季度报告")=="REPORT"
    assert classify("2026年三季报") == "REPORT"
    assert classify("关于前期会计差错更正及追溯调整的公告") == "CORRECTION"
    assert classify("关于2026年半年度报告的更正公告") == "CORRECTION"
    assert classify("2026年度向特定对象发行股票预案（修订稿）") == "OTHER"
    assert classify("2026年度向特定对象发行股票募集资金使用可行性分析报告（修订稿）") == "OTHER"
    assert classify("关于独立财务顾问报告的修订稿")=="OTHER"
    assert classify("撤回业绩预告的公告")=="WITHDRAWAL"
    result = extract(["单位：元  年初至报告期末\n归属于上市公司股东的净利润"
                      " 1,359,690,136.95 1,323.97% 5,601,710,137.72 3,013.86%"],
                     "2026年三季度报告", "REPORT")
    assert result["fields"]["net_profit"]["single_quarter"]=="1359690136.95"
    assert result["fields"]["net_profit"]["lower"]=="5601710137.72"
    with pytest.raises(ValueError):
        attachment("cninfo", "https://untrusted.example/1.pdf")


def test_wrapped_financial_rows_keep_current_and_comparison_columns_separate():
    forecast = extract(["项目         本报告期                上年同期\n"
                        "归属于上市公司股东的净       盈利：510,000万元～600,000万元\n"
                        "利润                                           盈利：17,989.61万元"],
                       "2026年前三季度业绩预告", "FORECAST")
    assert forecast["period_end"] == "2026-09-30"
    assert forecast["fields"]["net_profit"]["lower"] == "5100000000"
    assert forecast["fields"]["net_profit"]["upper"] == "6000000000"
    assert forecast["fields"]["net_profit"]["previous_year"] == "179896100.00"
    report = extract(["本报告期             年初至报告期末\n"
                      "归属于上市公司股东     1,359,690,136.95   1,323.97%   "
                      "5,601,710,137.72   3,013.86%\n的净利润（元）\n"
                      "经营活动产生的现金     —                 —   "
                      "5,645,040,783.68   157.40%\n流量净额（元）"],
                     "2026年三季度报告", "REPORT")
    assert report["fields"]["net_profit"]["single_quarter"] == "1359690136.95"
    assert report["fields"]["net_profit"]["lower"] == "5601710137.72"
    assert report["fields"]["operating_cash"]["lower"] == "5645040783.68"
    assert "single_quarter" not in report["fields"]["operating_cash"]


def test_forecast_loss_sign_and_explicit_quarter_basis():
    result = extract([
        "业绩预告期间：2026年7月1日至2026年9月30日\n以合并口径\n"
        "项目         本报告期                上年同期\n"
        "归属于上市公司股东的净利润     亏损：5,000万元至6,000万元     亏损：2,000万元",
    ], "2026年第三季度业绩预告", "FORECAST")
    assert result["financial_context"]["scope"] == "CONSOLIDATED"
    assert result["financial_context"]["basis"] == "SINGLE_QUARTER"
    profit = result["fields"]["net_profit"]
    assert (profit["lower"], profit["upper"], profit["previous_year"]) == (
        "-60000000", "-50000000", "-20000000")


def test_multi_period_and_conflicting_financial_notices_never_publish_single_period_amounts():
    for title, text, expected in (
        ("关于前期会计差错更正", "追溯调整 2022年度 2023年度", "MULTIPLE_PERIODS"),
        ("关于2026年第三季度报告的更正", "报告期间：2026年1月1日至2026年6月30日",
         "CONFLICTING_PERIODS"),
    ):
        result = extract([f"{text}\n归属于上市公司股东的净利润：调整至100万元"],
                         title, "CORRECTION")
        assert result["financial_context"]["review_reason"] == expected
        assert result["period_end"] is None and not result["fields"]
        assert result["parse_state"] == "TEXT_ONLY"


@pytest.mark.parametrize("match_count,fail_parser", [(1, False), (1, True), (2, False), (31, False)])
def test_exchange_pdf_fallback_binds_unique_mirror_and_keeps_budget(root, match_count, fail_parser):
    calls = []
    title = "龙元建设关于债务逾期的公告"
    code = "SH600491"

    def dispatch(kind, params):
        if kind == "issuers":
            return {"stockList": [{"code": "600491", "orgId": "org600491"}]}
        if kind == "sse":
            return {"pageHelp": {"total": 1}, "result": [{
                "URL": "/disclosure/listedinfo/announcement/c/new/2026-11-20/600491_risk.pdf",
                "SECURITY_CODE": code[2:], "SSEDATE": DAY, "TITLE": title,
            }]}
        if kind == "pdf":
            if params["source"] == "sse":
                raise HTTPProviderError("返回HTML", category="FORMAT")
            return b"%PDF-mirror"
        if params["stock"]:
            if params["seDate"] == f"{DAY}~{DAY}":
                entries = [row(DAY, i, sse=True, title=title)
                           for i in range(1, min(match_count, 30)+1)]
                return body(entries, match_count)
            raise HTTPProviderError("宽范围不可用", category="FORMAT")
        return body([], 0)

    def failed_parser(raw, timeout):
        raise ValueError("中断后续办")

    def parse(raw, timeout):
        assert raw == b"%PDF-mirror"
        return ["关于债务逾期的公告。"]

    transport = fake_source(dispatch, calls)
    c = collector(root, transport, parser=failed_parser if fail_parser else parse)
    result = c.run(**CASE, holdings=(code,))
    if fail_parser:
        assert result["state"] == "PARTIAL"
        result = collector(root, transport, parser=parse).run(**CASE, holdings=(code,))
    query = c.store.query(code=code, start=DAY, end=DAY, cutoff=NOW)
    fact = query.data["notices"][0]
    assert fact["source"] == "sse"
    pdf_sources = [params["source"] for kind, params in calls if kind == "pdf"]
    if match_count != 1:
        assert pdf_sources == ["sse"] and fact["document"] is None
        assert result["state"] == "PARTIAL"
        return
    assert result["state"] == "COMPLETE" and pdf_sources == ["sse", "cninfo"]
    document = fact["document"]
    origin = document["attachment_source"]
    assert origin["provider"] == "cninfo" and origin["document_id"] == "cn:1"
    from china_stock_sim.market.evidence import evidence_manifest

    closure = evidence_manifest(c.repo, [], observation_ids=query.observation_ids)
    assert {origin["match_ref"], document["pdf"]["_evidence_ref"]["path"]} <= {
        obj["path"] for obj in closure["files"]}


def test_two_recent_reports_can_request_exact_prior_year_pdfs(root):
    calls = []
    filings = [
        row(DAY, 1, title="2026年第三季度报告"),
        row("2026-08-29", 2, title="2026年半年度报告"),
        row("2025-10-29", 3, title="2025年第三季度报告"),
        row("2025-08-29", 4, title="2025年半年度报告"),
        row("2025-08-28", 5, title="2024年年度报告"),
    ]

    def dispatch(kind, params):
        if kind == "pdf":
            return b"%PDF-case"
        begin, end = params["seDate"].split("~")
        values = []
        if params["column"] == "szse":
            if params["stock"]:
                values = [entry for entry, day in zip(filings, (
                    DAY, "2026-08-29", "2025-10-29", "2025-08-29", "2025-08-28"), strict=True)
                          if begin <= day <= end]
            elif end == DAY:
                values = filings[:1]
        return body(values, len(values))

    def parser(raw, timeout):
        return ["单位：元  本报告期  年初至报告期末\n"
                "归属于上市公司股东的净利润      10   5.0%    20   5.0%\n"
                "扣除非经常性损益后的净利润      10   5.0%    20   5.0%"]

    c = collector(root, fake_source(dispatch, calls), parser=parser)
    result = c.run(**CASE)
    assert result["state"] == "COMPLETE", result
    requested = [params["path"].split("/")[-1] for kind, params in calls if kind == "pdf"]
    assert requested == ["1.pdf", "2.pdf", "3.pdf", "4.pdf"]
    details = c.store.query(code=CODE, start="2025-08-28", end="2026-11-22", cutoff=NOW)
    assert details.ready
    assert len([p for p in details.data["notices"] if p["document"]]) == 4


def test_missing_pdf_extra_does_not_download_body(root, monkeypatch):
    monkeypatch.setattr("china_stock_sim.market.disclosure_collect.find_spec", lambda _: None)
    calls = []
    result = collector(root, fake_source(make_market_case, calls)).run(**CASE, holdings=(CODE,))
    assert result["state"] == "PARTIAL"
    assert not any(kind == "pdf" for kind, _ in calls)
    assert any(issue["kind"] == "PDF_PARSER_UNAVAILABLE" for issue in result["issues"])
    data = DisclosureStore(root).query(code=CODE, start=DAY, end=DAY, cutoff=NOW)
    assert data.ready and data.data["coverage_applies_to"] == "DIRECTORY_ONLY"
    assert data.data["notices"][0]["document_state"] == "MISSING"


def test_quarterly_report_percent_headers_and_cross_page_cash_label():
    report = extract([
        "单位：元  币种：人民币\n本报告期比上年同期增减变动幅度(%)   "
        "年初至报告期末比上年同期增减变动幅度(%)\n"
        "归属于上市公司股       -704,308,245.81   -115.49   -1,509,185,601.63   -488.48\n"
        "东的净利润\n"
        "经营活动产生的现       364,481,274.33   65.28   1,328,717,063.35   259.63\n\n"
        "                         1/14",
        "第三季度报告\n\n金流量净额",
    ], "2026年第三季度报告", "REPORT")
    assert report["fields"]["net_profit"]["lower"] == "-1509185601.63"
    assert report["fields"]["net_profit"]["growth_percent"] == "-488.48"
    assert report["fields"]["operating_cash"]["lower"] == "1328717063.35"


def test_explicit_market_reuse_uses_priorities_and_existing_updater(root, monkeypatch):
    calls = []

    def update(service, request, **kwargs):
        assert request.as_of == DAY
        assert request.ordered_codes == (CODE,)
        assert request.history_sessions == 20
        calls.append(kwargs)
        return {"state": "COMPLETE", "requests_this_run": 0, "job_id": "existing-api"}

    monkeypatch.setattr("china_stock_sim.market.service.MarketDataService.update", update)
    transport = fake_source(make_market_case, [])

    def parser(raw, timeout):
        return ["归属于上市公司股东的净利润 盈利 5000万元至6000万元"]

    assert collector(root, transport, parser=parser).run(
        **CASE, holdings=(CODE,))["reused_market_update"] is None
    assert not calls
    scoped = {**CASE, "download_market": True}
    result = collector(root, transport, parser=parser).run(**scoped, holdings=(CODE,))
    assert result["reused_market_update"]["state"] == "COMPLETE"
    assert len(calls) == 1 and calls[0]["max_requests"] == 32
    assert 0 < calls[0]["budget_seconds"] <= 60 and calls[0]["reuse_business_session"]
    assert calls[0]["index_history_code"] == "SH000300"


def test_open_entry_reuses_issuer_priority_without_a_second_new_candidate_slot(root):
    calls = []
    c = collector(root, fake_source(make_market_case, calls),
                  parser=lambda raw, timeout: ["业绩预告期间2026年1月1日至2026年9月30日"])
    result = c.run(**CASE, open_entries=(CODE,))
    assert result["priority_codes"] == [CODE]
    assert result["deep_read_codes"] == []
    windows = [params["seDate"] for kind, params in calls
               if kind == "cninfo" and params.get("stock")]
    assert windows and all(value.startswith("2025-07-06~") for value in windows)
    assert c.store.query(code=CODE, start="2025-07-06", end=NOW[:10], cutoff=NOW).ready


def test_two_undated_corrections_one_issuer_and_one_history_window(root, monkeypatch):
    calls = []
    def dispatch(kind, params):
        if kind == "pdf":
            return b"%PDF-example"
        if params["column"] == "szse" and (requested_day(params) == DAY or params["stock"]):
            return body([row(DAY, i, title=title) for i, title in (
                (811, "关于前期会计差错更正及追溯调整的公告"), (812, "前期差错更正后的财务报表"))], 2)
        return body([], 0)
    c = collector(root, fake_source(dispatch, calls), parser=lambda *_: ["追溯调整2023年度和2025年度。"])
    first = c.run(**CASE)
    assert first["deep_read_codes"] == [CODE]
    assert first["round"]["pdf_count"] == 2 and len(first["document_observation_ids"]) == 2
    assert c.store.coverage(CODE, "2025-07-06", "2026-11-22")
    calls.clear()
    again = c.run(**CASE)
    assert again["reason"] == "WAIT_FOR_NEW_DISCLOSURE_OR_DATE" and again["batches"] == 1 and not calls

    from china_stock_sim.market import disclosure_collect as rules

    for i, key in enumerate(("PAIRING_RULE", "SCAN_RULE"), 2):
        monkeypatch.setattr(rules, key, "updated")
        refreshed = c.run(**CASE)
        assert refreshed["batches"] == i and not calls
        assert c.run(**CASE)["batches"] == i and not calls
    assert not rules._review_current({"ocr_review": {"engine": "Vision"}, "scan_rule": "old"})
    assert rules._review_current({"ocr_review": {"engine": "Vision"}, "scan_rule": "updated"})
    for metadata in ({"ocr_review": {"engine": "Vision"}}, {"scan_identifiers": {"issuer": "verified"}},
                     {"mixed_report": None}):
        assert not rules._review_current(metadata)
        assert not rules._review_current(dict(metadata, scan_rule="previous"))
        assert rules._review_current(dict(metadata, scan_rule="updated"))
    staged = {"ocr_failures": 2, "attempt_rule": "old", "blob": "same"}
    rules._bind_scan_attempts(staged)
    assert staged == {"attempt_rule": "updated", "blob": "same"}
    staged["ocr_failures"] = 2
    rules._bind_scan_attempts(staged)
    assert staged["ocr_failures"] == 2


def test_explicit_related_older_undated_body_is_collected_with_current_version(root):
    two_days = "2026-10-23"
    calls = []
    def feed(kind, params):
        if kind == "pdf":
            return b"%PDF-fixture"
        if params["column"] != "szse":
            return body([], 0)
        current = row(DAY, 811, title="前期会计差错更正公告")
        current["associateAnnouncement"] = "812"
        older = row(two_days, 812, title="关于前期会计差错更正的补充公告")
        return body([current, older], 2) if params["stock"] else (
            body([current], 1) if requested_day(params) == DAY else body([], 0))
    c = collector(root, fake_source(feed, calls), parser=lambda *_: ["更正事项尚待核实。"])
    receipt = c.run(**CASE)
    assert receipt["round"]["pdf_count"] == 2, receipt
    assert {r["payload"]["document_id"] for r in c.store.documents(CODE, two_days, DAY)} == {"cn:811", "cn:812"}


@pytest.mark.parametrize('dispatched', [0, 1])
def test_market_allowance_survives_failed_update_and_restart(root, monkeypatch, dispatched):
    attempts = []

    def update(service, req, *, before_provider_request, max_requests, **options):
        attempts.append(max_requests)
        if len(attempts) == 1:
            if dispatched:
                before_provider_request()
                raise KeyboardInterrupt
            raise ValueError('failed before dispatch')
        before_provider_request()
        return {'state': 'COMPLETE', 'requests_this_run': 1, 'job_id': 'test'}

    monkeypatch.setattr('china_stock_sim.market.service.MarketDataService.update', update)
    args = {**CASE, 'download_market': True, 'holdings': (CODE,)}
    def new():
        return collector(root, fake_source(make_market_case, []),
                         parser=lambda *_: ['归属于上市公司股东的净利润 盈利 5000万元至6000万元'])
    if dispatched:
        with pytest.raises(KeyboardInterrupt):
            new().run(**args)
    else:
        first = new().run(**args)
        assert first['remaining_market_requests'] == 32 and first['state'] == 'PARTIAL'
    resumed = new()
    resumed.clock = lambda: datetime.fromisoformat(NOW) + timedelta(minutes=15)
    result = resumed.run(**args)
    assert attempts == [32, 32 - dispatched]
    assert result['state'] == 'COMPLETE' and result['remaining_market_requests'] == 31 - dispatched


def test_directory_limit_rechecks_local_proof_and_allows_body_and_market(root, monkeypatch):
    from china_stock_sim.market.disclosure_collect import save_state, state_value

    day = '2026-11-19'
    def unavailable(kind, params):
        if kind != 'cninfo' or requested_day(params) == day:
            raise ValueError('fixture timeout')
        return make_market_case(kind, params)

    first = collector(root, fake_source(unavailable, [])).run(**CASE)
    assert len(first['missing_windows']) == 2
    path = root / 'data/state/disclosures' / f'target-{TARGET}.json'
    state = state_value(path, {})
    state['directories'] = 128
    save_state(path, state)
    healthy = collector(root, fake_source(make_market_case, []))
    assert healthy.prewarm(start=day, end=day, download=True)['state'] == 'COMPLETE'
    def market(service, req, *, before_provider_request, **options):
        before_provider_request()
        return {'state': 'COMPLETE', 'requests_this_run': 1, 'job_id': 'test'}

    monkeypatch.setattr('china_stock_sim.market.service.MarketDataService.update', market)
    calls = []
    resumed = collector(root, fake_source(make_market_case, calls), parser=lambda *_: ['净利润'])
    result = resumed.run(**{**CASE, 'download_market': True})
    assert result['missing_windows'] == [] and result['round']['directories'] == 0
    assert result['round']['pdf_count'] == 1 and result['remaining_market_requests'] == 31
    assert [kind for kind, _ in calls] == ['pdf']


def test_same_order_time_correction_crossing_market_cutoff_invalidates_window():
    from china_stock_sim.market.disclosure_catalog import same_membership
    def page(stamp):
        return {'identity_keys':['same'], 'total':1, 'signature':stamp, 'times':[stamp]}
    today = '2026-11-27T'
    cutoff = datetime.fromisoformat(today+'09:00:00+08:00')
    observed = datetime.fromisoformat(today+'08:00:00+08:00')
    before = page(today+'08:59:59+08:00')
    assert same_membership(before, page(today+'08:59:58+08:00'), 'cninfo', observed, cutoff)
    assert not same_membership(before, page(today+'09:00:00+08:00'), 'cninfo', observed, cutoff)


def test_report_amendment_binds_only_one_original_and_explicitly_named_revised_report():
    from datetime import datetime

    from china_stock_sim.common.strategy_four_market import _report_corrections
    from china_stock_sim.market.contracts import DataResult
    from china_stock_sim.market.disclosure_text import extract
    stamp = datetime.fromisoformat("2026-12-01T18:00:00+08:00")
    title = "2026年半年度报告"
    def row(ident, day, category, heading, text):
        document = extract(["证券代码：603289 证券简称：示例。 " + text], heading, category)
        date = day + "T12:00:00+08:00"
        return dict(observation_id=ident, document_id=ident, category=category, date=day, source="cninfo",
                    code="SH603289", issuer_id="one", title=heading, published_at=date,
                    available_at=date, document=dict(**document, catalog_observation_id=ident, available_at=date,
                                                      pdf={"_evidence_ref": {"sha256": ident*64}}))
    original = row("a", "2026-08-29", "REPORT", title, title)
    change = row("b", "2026-11-28", "CORRECTION", "关于"+title+"的更正公告",
                 "公司于2026年8月29日披露了公司《"+title+"》。更正后的《"+title+"》详见交易所。")
    revised = row("c", "2026-11-28", "CORRECTION", title+"（更正后）", title)
    def links(*rows):
        view = DataResult("READY", {"notices": rows}, (), tuple(r["observation_id"] for r in rows))
        return _report_corrections(view, stamp)
    assert set(links(change, revised, original)) == {"b", "c"}
    assert links(revised, original) == {}
    assert links(change, revised, original, {**original,"observation_id":"d"}) == {}
    assert links(change, {**revised, "issuer_id":"two"}, original) == {}
    assert links(change, revised, {**original,"available_at":"2026-12-02T18:00:00+08:00"}) == {}


def test_physical_financial_cells_preserve_sign_and_reject_merged_glyphs():
    from china_stock_sim.market.disclosure_text import extract
    header = "公司代码：603289  主要会计数据  单位：元  本报告期  上年同期\n"
    value = extract([header + "经营活动产生的现金流量净额     -5,735.14     -45,273.06"],
                    "2026年半年度报告（更正后）", "CORRECTION")
    cash = value["fields"]["operating_cash"]
    assert (cash["lower"], cash["previous_year"], cash["page"]) == ("-5735.14", "-45273.06", 1)
    merged = extract([header + "营业收入     1,234.561,789.25"], "2026年半年度报告", "REPORT")
    assert "revenue" not in merged["fields"]


def test_dense_window_progress_can_earn_more_than_initial_target_requests(root):
    from china_stock_sim.market.disclosure_collect import state_value
    calls = []
    def dispatch(kind, params):
        day = requested_day(params)
        if day != "2026-11-22" or params["column"] != "sse":
            return body([], 0)
        total, page = 4220, params["pageNum"]
        rows = [row(day, i, sse=True, title="例行事项")
                for i in range((page-1)*30+1, min(total, page*30)+1)]
        return body(rows, total, page)
    source = fake_source(dispatch, calls)
    for _ in range(12):
        result = collector(root, source).run(**CASE)
        if result["state"] == "COMPLETE":
            break
    state = state_value(root / f"data/state/disclosures/target-{TARGET}.json", {})
    assert result["state"] == "COMPLETE", (result.get("reason"), state.get("granted_limits"))
    assert state["directories"] > 128 and state["granted_limits"]["directories"] >= state["directories"]
    paid = state["directories"]
    replay = collector(root, lambda *args, **kwargs: pytest.fail("unexpected dispatch")).run(**CASE)
    assert replay["state"] == "UNCHANGED"
    assert state_value(root / f"data/state/disclosures/target-{TARGET}.json", {})["directories"] == paid


@pytest.mark.parametrize(("title", "category"), [
    ("年报信息披露重大差错责任追究制度（2026年12月修订）", "OTHER"),
    ("《年度报告信息披露重大差错责任追究办法》(修订稿)", "OTHER"),
    ("关于修订《年报信息披露重大差错责任追究制度》的公告", "OTHER"),
    ("2026年半年度报告（更正后）", "CORRECTION"),
    ("关于2026年半年度报告的更正公告", "CORRECTION"),
    ("关于前期会计差错更正及追溯调整的公告", "CORRECTION"),
    ("关于更正2026年年度报告并修订年报信息披露重大差错责任追究制度的公告", "CORRECTION"),
    ("关于年报信息披露重大差错责任追究制度及立案事项的公告", "RISK"),
    ("关于撤回业绩预告的公告", "WITHDRAWAL"),
])
def test_accountability_document_is_classified_by_its_whole_subject(title, category):
    assert classify(title) == category


def test_sealed_legacy_governance_member_is_verified_and_omitted_before_limit(root, monkeypatch):
    from china_stock_sim.market import disclosure_catalog

    store = DisclosureStore(root)
    policy = "年报信息披露重大差错责任追究制度（2026年12月修订）"
    correction = "关于2026年半年度报告的更正公告"
    lookup = {policy: "CORRECTION", correction: "CORRECTION"}
    with monkeypatch.context() as legacy:
        legacy.setattr(disclosure_catalog, "classify", lookup.__getitem__)
        feed = body([row(DAY, 1, title=policy), row(DAY, 2, title=correction)], 2)
        page = normal_page(feed, "cninfo", "SZ", DAY, DAY, 1)
        record = {"provider": "cninfo", "fetched_at": NOW,
                  "params": disclosure_catalog.page_params("cninfo", "SZ", DAY, DAY, 1),
                  "raw_text": json.dumps(feed), "page_signature": page["signature"]}
        raw = store.repo.save_raw(record)
        check_time = "2026-11-22T21:00:02+08:00"
        check = store.repo.save_raw({**record, "fetched_at": check_time})
        store.publish_catalog("SZ", DAY, DAY, [raw], [page], [check], source="cninfo",
                              fetched_at=NOW, available_at=check_time)
    ready = store.query(market="SZ", start=DAY, end=DAY, cutoff=check_time, limit=1)
    assert ready.ready and [r["title"] for r in ready.data["notices"]] == [correction]
    proof = ready.data["coverage"][0]
    assert len(proof["member_ids"]) == proof["core_rows"] == 2
    assert set(proof["member_ids"]) <= set(ready.observation_ids)
    original = next(row for row in store.repo.by_ids(proof["member_ids"])
                    if row["payload"]["title"] == policy)
    assert original["payload"]["category"] == "CORRECTION"
    direct = store.query(code=CODE, start=DAY, end=DAY, cutoff=check_time, limit=1)
    assert [r["title"] for r in direct.data["notices"]] == [correction]
    assert original["id"] in direct.observation_ids
    with monkeypatch.context() as isolated:
        isolated.setattr(store.repo, "by_ids", lambda ids: pytest.fail("unexpected read"))
        assert store.core_notices([]) == ([], [])
    # A missing original cannot silently qualify as a confirmed nonfinancial notice.
    (root / original["raw_ref"]).unlink()
    assert store.query(market="SZ", start=DAY, end=DAY, cutoff=check_time).state == "CORRUPT"


def test_incomplete_windows_stop_market_fetch_for_stale_policy_candidate(root, monkeypatch):
    c = collector(root, lambda *args, **kwargs: pytest.fail("external request"))
    document = normal_page(body([row(DAY, title="年报信息披露重大差错责任追究制度（2026年12月修订）")], 1),
                           "cninfo", "SZ", DAY, DAY, 1)["rows"][0]
    assert document["category"] == "OTHER"
    stored = {**document, "category": "CORRECTION"}
    identity, = c.repo.put("disclosure", [stored], {"provider": "cninfo", "fetched_at": NOW},
                           key_fields=("code", "document_id"))
    c._reset_run()
    c.round = {"directories": 0}
    c.state = {"candidates": {CODE: identity}}
    monkeypatch.setattr(c, "_try_window", lambda scope: None)
    monkeypatch.setattr(c.market, "update", lambda *args, **kwargs: pytest.fail("market dispatch"))
    count, market = c._run(DAY, DAY, DAY, [DAY], DAY, (), (), True, ())
    assert count is False and market is None and not c.state["candidates"]


def _checkpoint_for_quota(root, processed, expected):
    from china_stock_sim.market.disclosure_collect import save_state

    sample = collector(root, lambda *args, **kwargs: pytest.fail("unexpected network"))
    sample.target_path = sample.state_dir / f"target-{TARGET}.json"
    sample.cutoff = datetime.fromisoformat(TARGET + "T09:00:00+08:00")
    sample.state = {
        "target": TARGET, "directories": 149, "granted_limits": {"directories": 157},
        "seconds": 0, "work_grants": {}, "completed": {}, "attachments": {}, "candidates": {},
    }
    scope = ["SH", DAY, DAY]
    parts = {"checkpoint": {"scope": scope, "source": "cninfo",
                            "refs": [str(i) for i in range(processed)], "expected_pages": expected}}
    save_state(sample.state_dir / "partitions.json", parts)
    missing = [{"market": "SH", "date": DAY}]
    previous = {"pages": [{"scope": scope, "source": "cninfo", "processed": processed,
                           "expected": expected}], "issues": [{"kind": "COVERAGE_GAP"}]}
    return sample, (missing, previous, NOW[:10], 120)


@pytest.mark.parametrize(("processed", "expected", "cost"), [
    (13, 13, 3), (10, 13, 6), (0, 13, 15), (1, 1, 2), (0, 1, 2), (12, 150, 64),
])
def test_directory_grant_covers_resume_and_distinct_seal_boundaries(root, processed, expected, cost):
    sample, args = _checkpoint_for_quota(root, processed, expected)
    assert sample._grant_work(*args)
    assert sample.state["granted_limits"]["directories"] == 149 + 8 + cost
    receipt, = sample.state["work_grants"]["directories"].values()
    assert receipt["requests_required"] == cost
    sample.state["directories"] += cost
    assert not sample._grant_work(*args)
    assert sample.state["granted_limits"]["directories"] == 149 + 8 + cost


@pytest.mark.parametrize(("old_delta", "corrected"), [(2, True), (3, False), (1, False)])
def test_prior_directory_grant_only_repairs_proven_short_allocation_once(root, old_delta, corrected):
    from china_stock_sim.market.disclosure_collect import state_value

    sample, args = _checkpoint_for_quota(root, 13, 13)
    # Recreate the legacy key independently, including the observed page high-water marks.
    from china_stock_sim.market.storage import digest
    water = {"SH:" + DAY + ":cninfo": 13, "SH:" + DAY + ":sse": 0}
    key = digest([NOW[:10], [("SH", DAY)], sorted(water.items()), {}, [], 0, 0, ["COVERAGE_GAP"]])
    original = {"before": 157 - old_delta, "after": 157, "at": NOW}
    sample.state["window_high_water"] = water
    sample.state["work_grants"] = {"directories": {key: dict(original)}}
    assert bool(sample._grant_work(*args)) == corrected
    if corrected:
        assert sample.state["granted_limits"]["directories"] == 160
        sample.state = state_value(sample.target_path, {})
        receipt = sample.state["work_grants"]["directories"][key]
        assert receipt == {**original, "resume_correction": {
            "before": 157, "after": 160, "at": NOW, "requests_required": 3,
        }}
        sample.state["directories"] += 3
        assert not sample._grant_work(*args)
        assert sample.state["granted_limits"]["directories"] == 160
    else:
        assert sample.state["granted_limits"]["directories"] == 157


def test_saved_issuer_gap_wakes_before_midnight_even_after_market_directories_are_complete(root):
    from china_stock_sim.market.disclosure_collect import save_state, state_value

    c = collector(root, fake_source(make_market_case, []),
                  parser=lambda raw, timeout: ["归属于上市公司股东的净利润 盈利 5000万元至6000万元"])
    path = c.state_dir / f"target-{TARGET}.json"
    # Ten single-page market scopes (open/close checks), then the eight protected requests.
    save_state(path, {"target": TARGET, "as_of": DAY, "quota_contract": "TARGET_RESOURCES",
                      "batches": 0, "seconds": 0, "directories": 100, "pdf_count": 0, "pdf_bytes": 0,
                      "attachments": {}, "candidates": {}, "completed": {}, "status": None})
    first = c.run(**CASE)
    assert first["directories_required"] == first["directories_complete"] == 10
    assert first["missing_windows"] == []
    assert first.get("next_retry_at") is None
    # A previous release persisted its midnight prediction even with issuer work ready.
    old = state_value(path, {})
    old["last_result"].update(next_retry_at=TARGET + "T00:00:00+08:00", wait_reason="WAIT_FOR_MIDNIGHT_WINDOWS")
    save_state(path, old)
    assert any(i.get("kind") == "COVERAGE_GAP" and i["scope"][0] == CODE for i in first["issues"])
    calls = []
    second = collector(root, fake_source(make_market_case, calls)).run(**CASE)
    assert second["state"] == "COMPLETE", second
    assert second["remaining_directory_requests"] >= 8
    assert [params["pageNum"] for kind, params in calls if kind == "cninfo"] == [1, 1]
    assert all(params["stock"].startswith("002466,") for kind, params in calls if kind == "cninfo")
    before = state_value(path, {})["directories"]
    assert collector(root, lambda *args, **kwargs: pytest.fail("unexpected repeat")).run(**CASE)["state"] == "UNCHANGED"
    assert state_value(path, {})["directories"] == before


def test_only_bound_issuer_scopes_and_real_fallback_sources_earn_grants(root):
    from china_stock_sim.market.disclosure_collect import save_state
    from china_stock_sim.market.storage import digest

    c, _ = _checkpoint_for_quota(root, 1, 1)
    first, end, holding_since = "2026-11-18", NOW[:10], "2026-11-05"
    history = (datetime.fromisoformat(first) - timedelta(days=500)).date().isoformat()
    owned, sh_candidate, other = "SZ000001", "SH603686", "SH600001"
    valid = [(CODE, history, end), (sh_candidate, history, end), (owned, holding_since, end)]
    c.state["candidates"] = {CODE: "observation-1", sh_candidate: "observation-2"}
    def direct(scope):
        return {"kind": "COVERAGE_GAP", "scope": list(scope), "reason": "WAIT_FOR_MIDNIGHT_WINDOWS"}
    previous = {"issues": [direct(s) for s in [*valid, (other, history, end), (CODE, "2000-01-01", end),
                                               (owned, history, "2026-11-19")]]}
    pending = c._pending_issuer_windows(previous, first, end, holding_since, [owned], [])
    assert pending == sorted(valid)
    save_state(c.state_dir / "cooldowns.json", {"cninfo": TARGET + "T00:00:00+08:00"})
    assert not c._grant_work([], previous, end, 120, issuer_windows=[valid[0]])
    # SZSE cannot serve the issuer, but SSE can serve the SH issuer on its own.
    save_state(c.state_dir / "partitions.json", {digest(valid[1]): {
        "scope": list(valid[1]), "source": "sse", "refs": ["first"], "expected_pages": 2}})
    assert c._grant_work([], previous, end, 120, issuer_windows=pending)
    assert c.state["granted_limits"]["directories"] == 149 + 8 + 4
    c.state["directories"] += 4
    assert not c._grant_work([], previous, end, 120, issuer_windows=pending)


def test_directory_slice_matches_the_source_the_collector_will_try_first(root):
    from china_stock_sim.market.disclosure_collect import save_state

    c, args = _checkpoint_for_quota(root, 3, 13)
    # A shorter saved SSE alternative does not reduce CNINFO's first-route allowance.
    args[1]["pages"].append({"scope": ["SH", DAY, DAY], "source": "sse",
                             "processed": 3, "expected": 3})
    assert c._grant_work(*args)
    assert c.state["granted_limits"]["directories"] == 149 + 8 + 13
    # Another source becomes the actual first usable route after CNINFO enters cooldown.
    save_state(c.state_dir / "cooldowns.json", {"cninfo": TARGET + "T00:00:00+08:00"})
    c.state["directories"] += 13
    assert c._grant_work(*args)
    assert c.state["granted_limits"]["directories"] == 149 + 13 + 8 + 3
    c.state["directories"] += 3
    assert not c._grant_work(*args)


def test_committed_unspent_slice_resumes_its_past_midnight_wait_without_another_grant(root):
    from china_stock_sim.market.disclosure_collect import state_value

    c, args = _checkpoint_for_quota(root, 13, 13)
    assert c._grant_work(*args)
    # A new collector sees the committed grant but the last round predates its use.
    resumed, args = _checkpoint_for_quota(root, 13, 13)
    resumed.state = state_value(c.target_path, {})
    old_grants = json.dumps(resumed.state["work_grants"], sort_keys=True)
    assert not resumed._grant_work(*args)
    assert resumed._grant_work(*args, resource_wait=True)
    assert json.dumps(resumed.state["work_grants"], sort_keys=True) == old_grants
    resumed.state["directories"] += 3
    assert not resumed._grant_work(*args, resource_wait=True)


@pytest.mark.parametrize("stale", [None, "discovery_identity", "document_identity"])
def test_visible_market_gaps_recomputed_before_dispatch_if_discovery_identity_changes(root, stale, monkeypatch):
    from china_stock_sim.market.disclosure_collect import save_state, state_value

    calls = []
    transport = fake_source(lambda _kind, _params: body([], 0), calls)
    c = collector(root, transport)
    path = c.state_dir / f"target-{TARGET}.json"
    save_state(path, {"target": TARGET, "as_of": DAY, "quota_contract": "TARGET_RESOURCES",
                      "batches": 0, "seconds": 0, "directories": 102, "pdf_count": 0, "pdf_bytes": 0,
                      "attachments": {}, "candidates": {}, "completed": {}, "status": None})
    first = c.run(**CASE)
    assert (first["directories_complete"], first["directories_required"]) == (9, 10)
    assert first.get("next_retry_at") is None
    if stale:
        state = state_value(path, {})
        state[stale] = "prior-evidence-identity"
        save_state(path, state)

    c = collector(root, transport)
    checked = []
    prior_check = c.store.current_coverage
    def check(code, start, end, now):
        checked.append((code, start, end))
        return prior_check(code, start, end, now)
    prior_grant = c._grant_work
    def fund(*args, **kwargs):
        assert len(checked) == (10 if stale else 1)
        return prior_grant(*args, **kwargs)
    monkeypatch.setattr(c.store, "current_coverage", check)
    monkeypatch.setattr(c, "_grant_work", fund)
    calls.clear()
    result = c.run(**CASE)
    assert result["state"] == "COMPLETE"
    assert result["round"]["directories"] == len(calls) == 2


def test_directory_continuation_checks_funds_and_cooldowns_without_changing_checkpoint(root):
    from china_stock_sim.market.disclosure_collect import save_state

    c, args = _checkpoint_for_quota(root, 13, 13)
    before = json.dumps(c.state, sort_keys=True)
    assert c._grant_work(*args, directory_preview=True)
    assert json.dumps(c.state, sort_keys=True) == before
    assert not c.target_path.exists()
    assert c._grant_work(*args)
    assert c._grant_work(*args, directory_preview=True)
    c.state["directories"] += 3
    assert not c._grant_work(*args, directory_preview=True)
    # No progress, exhausted grant, and unrelated provider availability cannot bypass a wait.
    save_state(c.state_dir / "cooldowns.json", {k: TARGET + "T00:00:00+08:00" for k in ("sse", "cninfo")})
    assert not c._grant_work(*args, directory_preview=True)


@pytest.mark.parametrize("remaining", [31.11, 33, 38])
@pytest.mark.parametrize("midnight_reserve", [0, 120])
def test_directory_slice_can_dispatch_after_decision_reserve(root, remaining, midnight_reserve):
    c, (missing, previous, end, budget) = _checkpoint_for_quota(root, 10, 13)
    if not midnight_reserve:
        end = TARGET
        c.clock = lambda: datetime.fromisoformat(TARGET + "T00:08:00+08:00")
    c.state["seconds"] = 600 - midnight_reserve - remaining
    c.state["granted_limits"]["directories"] = 247
    c.state["directories"] = 211
    assert c._grant_work(missing, previous, end, budget)
    assert c.state["granted_limits"]["seconds"] == 720
    c.state["seconds"] += 120
    assert not c._grant_work(missing, previous, end, budget)
    assert c.state["granted_limits"]["seconds"] == 720


def test_midnight_reopens_both_market_directories_before_resuming(root):
    from china_stock_sim.market.disclosure_collect import save_state, state_value

    stamp = datetime.fromisoformat(NOW)
    calls = []

    def source(kind, params, *args, **kwargs):
        calls.append(kind)
        return json.dumps(body([], 0)).encode(), stamp.isoformat(), ""

    def run():
        return DisclosureCollector(root, clock=lambda: stamp, sleeper=lambda _: None,
                                   transport=source).run(**CASE)

    assert run()["directories_complete"] == 10
    path = root / f"data/state/disclosures/target-{TARGET}.json"
    state = state_value(path, {})
    state["seconds"] = 568.887
    save_state(path, state)
    stamp += timedelta(hours=4)
    calls.clear()
    result = run()
    assert result["state"] == "COMPLETE"
    assert result["directories_complete"] == result["directories_required"] == 12
    assert len(calls) == 8


def test_evening_refreshes_completed_morning_snapshot_and_rechecks_after_two_hours(root):
    calls = []
    now = datetime.fromisoformat(NOW).replace(hour=0, minute=5)
    def fetch(kind, params, timeout, **kw):
        calls.append(requested_day(params))
        return json.dumps(body([], 0)).encode(), now.isoformat(), "https://www.cninfo.com.cn/"
    c = DisclosureCollector(root, transport=fetch, clock=lambda: now, sleeper=lambda _: None)
    assert c.run(**CASE)["state"] == "COMPLETE"
    calls.clear()
    now = now.replace(hour=18, minute=10)
    assert not c.store.current_coverage("SH", now.date().isoformat(), now.date().isoformat(), now)
    assert c.run(**CASE)["state"] == "COMPLETE"
    assert calls == ["2026-11-22"] * 4
    assert c.run(**CASE)["state"] == "UNCHANGED"
    now += timedelta(hours=2, seconds=1)
    assert c.run(**CASE)["state"] == "COMPLETE"
    assert len(calls) == 8


def test_pending_document_grants_scale_with_unique_work_once(root):
    c = collector(root, None)
    c.cutoff = c.now() + timedelta(hours=1)
    c.target_path = c.state_dir / "test.json"
    c.state = dict(target=TARGET, directories=1, seconds=600, pdf_count=40, pdf_bytes=40*1024**2,
                   market_requests=0)
    pending = [{"kind": "DOCUMENT_PENDING", "scope": [CODE, doc]} for doc in ("cn:a", "sse:b", "cn:a")]
    assert c._grant_work([], {"issues": pending}, NOW[:10], 120)
    assert c.state["granted_limits"]["pdf_count"] == 43
    c.state["pdf_count"] = 43
    assert not c._grant_work([], {"issues": pending}, NOW[:10], 120)


@pytest.mark.parametrize("count", [9, 20, 101])
@pytest.mark.parametrize("qualified", [False, True])
def test_sealed_candidate_limit_matches_assembly_and_empty_decision(root, monkeypatch, count, qualified):
    from test_strategy_four import SESSIONS, bundle, packet, plan, security, upgraded

    from china_stock_sim.common import strategy_four_market as market_input
    from china_stock_sim.market.contracts import DataResult

    codes = [f"SZ002{i:03d}" for i in range(count)]
    def dispatch(kind, params):
        if params["column"] != "szse" or requested_day(params) != DAY:
            return body([], 0)
        index = params["pageNum"]
        rows = [{**row(DAY, i+1), "secCode": code[2:]} for i, code in enumerate(codes)]
        return body(rows[(index-1)*30:index*30], count, index)
    c = collector(root, fake_source(dispatch, []))
    seen = []
    monkeypatch.setattr(c, "_issuer_and_candidate", lambda code, *a: seen.append(code))
    result = c.run(**CASE)
    assert result["directories_complete"] == 10 and seen == sorted(codes, reverse=True)[:8]
    facts = {code: security(upgraded(code, scope="CONSOLIDATED" if qualified and code == seen[0]
                                     else "PARENT_ONLY")) for code in codes}
    ctx = packet(facts)
    class Projection:
        cutoff = datetime.fromisoformat(NOW)

        def read(self, method, **kwargs):
            if method == "disclosures":
                return c.market.disclosures(**kwargs, knowledge_cutoff=NOW)
            if method == "prices":
                return DataResult("WAITING_DATA")
            return DataResult("READY", list(SESSIONS[-20:]), observation_ids=("calendar",))
    monkeypatch.setattr(market_input, "_security", lambda projection, code, *a: facts[code])
    assembled = market_input.assemble_market(Projection(), TARGET, DAY, [], [], {"entry_history": []}, {})
    assert assembled["selected_new_issuers"] == seen
    bundle(ctx)["selected_new_issuers"] = seen
    for code in set(codes)-set(seen):
        del ctx.securities[code]
    decision = plan(ctx)
    assert decision.state == "READY" and len(decision.ordered_intents) == int(qualified)
    outside = [i for i in decision.calculation["exclusions"] if i["kind"] == "OUTSIDE_NEW_ISSUER_LIMIT"]
    assert len(outside) == count - 8 and all(i["evidence"] for i in outside)


def test_bar_only_deficit_grants_one_slice_per_distinct_scope(root):
    c = collector(root, None)
    c.cutoff = c.now() + timedelta(hours=1)
    c.target_path = c.state_dir / "test.json"
    c.state = dict(target=TARGET, directories=128, seconds=600, pdf_count=0, pdf_bytes=0, market_requests=32)
    issues = [{"kind": "CANDIDATE_BAR_PENDING", "scope": [CODE, DAY]}]
    assert c._grant_work([], {"issues": issues}, NOW[:10], 120)
    assert c.state["granted_limits"]["market_requests"] == 36
    c.state["market_requests"] = 36
    assert not c._grant_work([], {"issues": issues}, NOW[:10], 120)


def test_parser_retry_pins_body_without_duplicate_download(root):
    calls, attempts = [], []
    def parse(raw, timeout):
        attempts.append(timeout)
        if len(attempts) == 1:
            raise ValueError("公告 PDF 解析超时")
        return ["2026年前三季度业绩预增公告"]
    c = collector(root, fake_source(make_market_case, calls), parser=parse)
    c.run(**CASE)
    assert attempts == [8, 20] and sum(k == "pdf" for k, _ in calls) == 1

def test_link_objects_and_ambiguity():
    from china_stock_sim.market.disclosure_store import related_tokens

    assert related_tokens([{"announcementId": 123}, {"id": "123"}, {"document_id": "cn:124"}]) == (
        ["123", "cn:124"], False)
    for bad in ({"id": "1", "announcementId": "2"}, {"unexpected": "1"}, True, {"id": None}):
        assert related_tokens(bad)[1]
