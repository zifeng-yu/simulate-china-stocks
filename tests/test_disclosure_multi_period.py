"""Bounded replay of an issuer history seam, signed statements and a partially scanned audit."""

from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest
from test_strategy_four_application import D, N, env

from china_stock_sim.market.disclosure_collect import DisclosureCollector, _review_current
from china_stock_sim.market.disclosure_multi_period import mixed_report, reconcile, statement
from china_stock_sim.market.disclosure_restatement import SCAN_RULE
from china_stock_sim.market.disclosure_store import DisclosureStore
from china_stock_sim.market.service import MarketDataService

assert env
NAME = "示例股份有限公司"
NUMBER = "示例专审字[2026]第001号"
TITLE = "前期重大会计差错更正专项说明的审核报告"
NOTICE = (
    f"证券代码：600001证券简称：示例公告编号：2026-010{NAME}关于前期会计差错更正及追溯调整的公告"
    "采用追溯重述法更正事项对2021年度财务报表的影响合并资产负债表项目合并利润表项目"
    "归属于母公司股东的净利润-1.003.002.00合并现金流量表会计差错更正对合并现金流量表没有影响"
    "更正事项对2022年度财务报表的影响合并资产负债表项目合并利润表会计差错更正对合并利润表没有影响"
    "合并现金流量表会计差错更正对合并现金流量表没有影响"
    f"《{NAME}{TITLE}》（{NUMBER}）。如实反映了公司前期会计差错的更正情况。{NAME}董事会2026年12月9日"
)


def test_signed_periods_and_arithmetic():
    fact = statement(NOTICE)
    assert fact["periods"]["2021年度"]["parent_profit_yuan"] == ["-1.00", "3.00", "2.00"]
    assert fact["periods"]["2022年度"]["合并利润表"] == "UNCHANGED"
    for before, after in [("2022年度", "2026年度"), ("3.00", "4.00"), ("采用", "本期采用"),
                          ("合并资产负债表项目", ""), ("董事会", "监事会")]:
        assert statement(NOTICE.replace(before, after)) is None


def test_scan_only_fills_missing_pages():
    native = [NAME+TITLE+NUMBER, "截止2022年12月31日", NAME+"全体股东", "",
              "更正事项对2021年度财务报表的影响更正事项对2022年度财务报表的影响"]
    scan = ["", "", "", "鉴证结论如实反映了公司前期会计差错的更正情况", ""]
    assert mixed_report(native, scan)["scanned_pages"] == [4]
    assert not mixed_report(native, scan[:-1])
    scan[3] += "保留意见"
    assert not mixed_report(native, scan)


def _report(conclusion):
    native = [NAME+TITLE+NUMBER, "截止2022年12月31日", NAME+"全体股东。"
              "发表鉴证结论。以对专项说明是否不存在重大错报获取合理保证。", "",
              "更正事项对2021年度财务报表的影响更正事项对2022年度财务报表的影响"
              "营业范围（除依法须经批准项目外，凭营业执照依法自主开展经营活动）"]
    return mixed_report(native, ["", "", "", conclusion, ""])


@pytest.mark.parametrize("expression", [
    "未如实反映", "无法确认已如实反映", "没有如实反映", "不能如实反映", "是否如实反映",
])
def test_negated_and_uncertain_opinions_are_not_positive(expression):
    assert not statement(NOTICE.replace("如实反映", expression))
    assert not _report(f"鉴证结论{expression}了公司前期会计差错的更正情况。")


@pytest.mark.parametrize("supplement", [
    "撤回上述结论。", "补充核查发现存在重大错报。", "存在重大差异。", "更正原结论。",
    "鉴证结论如实反映了公司前期会计差错的更正情况。",
])
def test_contradictory_or_repeated_opinion_is_not_accepted(supplement):
    assert not statement(NOTICE.replace("更正情况。", "更正情况。"+supplement))
    assert not _report("鉴证结论如实反映了公司前期会计差错的更正情况。"+supplement)


def test_report_binds_same_subject_and_separates_scope_from_opinion():
    formal = ("三、鉴证结论我们认为，示例编制的《前期重大差错更正专项说明》已按照"
              "《企业会计准则》等相关规定编制，如实反映了示例前期会计差错的更正情况。")
    assert _report(formal)
    assert not _report(formal.replace("反映了示例", "反映了其他"))
    assert not _report(formal.replace("示例", "其他"))
    assert not _report("如实反映了公司前期会计差错的更正情况。")
    assert not _report(formal+"鉴证结论有误。")


@pytest.mark.parametrize("qualification", [
    "未按规定编制", "不按规定编制", "未按照企业会计准则的规定编制", "未遵循相关规定编制", "不满足相关规定编制",
])
def test_contradiction_before_affirmative_words_in_formal_opinion(qualification):
    assertion = qualification + "，如实反映了"
    assert not statement(NOTICE.replace("如实反映了", assertion))
    assert not _report("三、鉴证结论我们认为，示例编制的《前期重大差错更正专项说明》已按照"
                       "《企业会计准则》但" + assertion + "示例前期会计差错的更正情况。")


@pytest.mark.parametrize("change", [
    "current", "statement", "review", "scan", "id", "bad_document", "bad_context", "bad_statement", "bad_review",
])
def test_multi_period_requires_current_matched_documents(change):
    titles = ["关于前期会计差错更正及追溯调整的公告", NAME+TITLE,
              "更正后的2021年度、2022年度财务报表及附注"]
    rows = []
    for i, title in enumerate(titles):
        identity = dict(document_id=str(i), date="2026-12-09", code="SH600001")
        doc = dict(**identity, extractor_version=8, fields={}, catalog_observation_id=str(i),
                   pdf={"_evidence_ref": {"sha256": str(i)*64}}, source_excerpt=NAME+title)
        rows.append(dict(**identity, source="cninfo", category="CORRECTION", title=title,
                         observation_id=str(i), document=doc))
    fact = statement(NOTICE)
    review = _report("鉴证结论如实反映了公司前期会计差错的更正情况。")
    rows[0]["document"]["financial_context"] = {"multi_statement": fact}
    rows[1]["document"].update(mixed_report=review, scan_rule=SCAN_RULE)
    if change == "review":
        review.pop("opinion_rule")
    elif change == "statement":
        fact["opinion_rule"] = "old"
    elif change == "scan":
        rows[1]["document"]["scan_rule"] = "old"
    elif change == "id":
        rows[1]["document"]["document_id"] = "0"
    elif change == "bad_document":
        rows[0]["document"] = "invalid"
    elif change == "bad_context":
        rows[0]["document"]["financial_context"] = ["invalid"]
    elif change == "bad_statement":
        rows[0]["document"]["financial_context"]["multi_statement"] = 42
    elif change == "bad_review":
        rows[1]["document"]["mixed_report"] = ["invalid"]
    assert all(_review_current(r["document"]) for r in rows) == (change in ("current", "id"))
    before = deepcopy(rows)
    reconcile(rows, [{"payload": {"complete": True, "member_ids": ["0", "1", "2"]}}])
    if change == "current":
        assert all(r["document"]["financial_context"]["historical_only"] for r in rows)
    else:
        assert rows == before


def test_increment_only_with_matching_membership_and_provider(tmp_path, monkeypatch):
    store = DisclosureStore(tmp_path)
    base = dict(id="history", provider="cninfo", payload=dict(complete=True, member_ids=[],
                start="2025-07-01", source_rows=1))
    daily = dict(id="day", provider="cninfo", payload=dict(complete=True, member_ids=[], source_rows=1))
    actual = []
    store.repo = SimpleNamespace(select=lambda kind, **kw: [base] if kind == "disclosure_coverage" else actual,
                                 by_ids=lambda ids: [base])
    monkeypatch.setattr(store, "current_coverage", lambda *a, **kw: daily)
    args = ("SH600001", "2025-07-29", "2026-12-15", "2026-12-15T23:40:00+08:00")
    assert len(store.incremental_coverage(*args)) == 3
    daily["provider"] = "sse"
    assert not store.incremental_coverage(*args)
    daily["provider"] = "cninfo"
    actual.append(dict(id="new"))
    assert not store.incremental_coverage(*args)


@pytest.mark.parametrize("env", [{"report_day": "2026-11-17", "prior_session_only": True}], indirect=True)
def test_optional_resume_across_collector_restart(env, monkeypatch):
    settings, _, _, _, clock = env
    calls = []
    def unavailable(*a, **k):
        calls.append(1)
        raise OSError("offline")
    monkeypatch.setattr(MarketDataService, "update", unavailable)
    def run(seconds):
        collector = DisclosureCollector(settings.root, clock=lambda: clock()+timedelta(seconds=seconds),
                                        transport=unavailable, sleeper=lambda _: None)
        return collector.run(as_of=D, target=N, download=True, download_market=True,
                             discovery_sessions=5, budget_seconds=210)
    assert run(0)["earlier_collection"]["retries"] == 0
    before = len(calls)
    assert run(20)["state"] == "UNCHANGED" and len(calls) == before
    assert run(65)["earlier_collection"]["retries"] == 1
    assert len(calls) > before
