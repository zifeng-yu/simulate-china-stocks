from datetime import datetime

import pytest
import test_disclosure_data
from test_disclosure_data import (
    CASE,
    CODE,
    DAY,
    NOW,
    body,
    collector,
    fake_source,
    requested_day,
    row,
)

from china_stock_sim.common.strategy_four_market import _report_corrections
from china_stock_sim.market.disclosure_store import report_title_fields
from china_stock_sim.market.disclosure_text import extract

root = test_disclosure_data.root

SHORT = "2026年三季度报告"
FULL = "2026年第三季度报告"
ORIGINAL_DATE = "2026-10-30"
SUMMARY = "证券代码：002466 证券简称：测试股份\n"
HEAD = SUMMARY + FULL
CHANGE = SUMMARY + "公司于2026年10月30日披露了《" + FULL + "》。更正后的《" + FULL + "》另见原件。"


def quarter_observation(text, title=SHORT, code=CODE):
    report = extract([text], title, "REPORT")
    directory = {"code": code, "document_id": "cn:121", "title": title, "category": "REPORT",
                 "date": ORIGINAL_DATE, "issuer_id": "one"}
    notice = {"id": "a", "payload": directory}
    document = {"id": "b", "payload": {**directory, **report, "catalog_observation_id": "a",
                                        "pdf": {"_evidence_ref": {"sha256": "a" * 64}}}}
    return report_title_fields(notice, document)


def test_quarter_heading_has_a_source_and_retains_the_original_directory_title():
    assert quarter_observation(HEAD) == {
        "title": FULL, "catalog_title": SHORT,
        "title_source": {"document_observation_id": "b", "page": 1, "pdf_sha256": "a" * 64},
    }


@pytest.mark.parametrize(("page", "title", "code"), [
    (SUMMARY + "材料中引用《" + FULL + "》。", SHORT, CODE),
    (HEAD + "\n摘要\n报告摘要", SHORT, CODE),
    (HEAD + "\n证券代码：002714", SHORT, CODE),
    (HEAD, SHORT, "SH600123"),
    (HEAD, SHORT + "摘要", CODE),
    (HEAD + "\n2026年第一季度报告", SHORT, CODE),
    (SUMMARY + "2025年第三季度报告", SHORT, CODE),
    (HEAD + "\n母公司财务报表", SHORT, CODE),
    (HEAD, "2026年前三季度业绩预告", CODE),
])
def test_headings_without_corresponding_code_scope_and_full_report_are_not_projected(page, title, code):
    assert quarter_observation(page, title, code) == {}


@pytest.mark.parametrize("duplicate", [False, True])
def test_public_collection_and_read_bind_only_a_unique_cover(root, duplicate):
    old = row(ORIGINAL_DATE, 121, title=SHORT)
    notice = row(DAY, 122, title="关于" + FULL + "的更正公告")
    replacement = row(DAY, 123, title=FULL + "（更正后）")
    others = [row(ORIGINAL_DATE, 124, title=FULL)] if duplicate else []
    content = {"121": HEAD, "122": CHANGE, "123": HEAD, "124": HEAD}

    def dispatch(kind, params):
        if kind == "pdf":
            return b"%PDF-" + params["path"].split("/")[-1].split(".")[0].encode()
        found = []
        if params["column"] == "szse":
            if params["stock"]:
                found = [notice, replacement, old, *others]
            elif requested_day(params) == DAY:
                found = [notice, replacement]
        return body(found, len(found))

    c = collector(root, fake_source(dispatch, []), parser=lambda raw, _: [content[raw[5:].decode()]])
    receipt = c.run(**CASE)
    view = c.store.query(code=CODE, start="2025-07-06", end=NOW[:10], cutoff=NOW)
    locked = _report_corrections(view, datetime.fromisoformat(NOW))
    if duplicate:
        assert not locked
        assert any(issue["kind"] == "AMBIGUOUS_ORIGINAL_REPORT" for issue in view.issues)
        assert any(issue["kind"] == "RELATED_DOCUMENT_UNCONFIRMED" for issue in receipt["issues"])
        return
    assert view.ready
    actual = next(item for item in view.data["notices"] if item["document_id"] == "cn:121")
    assert (actual["title"], actual["catalog_title"]) == (FULL, SHORT)
    assert len(locked) == 2
    assert all(v[0] == actual["observation_id"] and len(v[2]) == 3 for v in locked.values())
    assert all(issue["kind"] != "RELATED_DOCUMENT_UNCONFIRMED" for issue in receipt["issues"])


def _basis_case(edit="", replace=""):
    from china_stock_sim.market.disclosure_text import _SourcePage, _statement_basis

    first = (
        "公司是否需追溯调整或重述以前年度会计数据\n□是 ☑否\n"
        "主要会计数据和财务指标 年初至报告期末"
    )
    table = (
        "2、合并年初到报告期末利润表\n单位：元\n项目  本期发生额  上期发生额\n"
        "一、营业总收入  123,456.78  162,348.06\n1.归属于母公司股东的净利润  -10,234.56  3,456.78"
    )
    if edit:
        first, table = first.replace(edit, replace), table.replace(edit, replace)
    amount = {"unit": "CNY", "precision": "POINT", "basis": "YEAR_TO_DATE", "page": 2}
    fields = {"revenue": {**amount, "lower": "123456.78", "previous_year": "162348.06"},
              "net_profit": {**amount, "lower": "-10234.56"},
              "recurring_profit": {**amount, "lower": "-10000.23"}}
    return _statement_basis([_SourcePage(first, 2), _SourcePage(table, 9)],
                            {"period_end": "2026-09-30", "scope": "UNCONFIRMED"}, fields)


def test_current_and_comparative_financials_require_same_group_and_unadjusted_period():
    proof = _basis_case()
    assert proof["summary_page"] == 2 and proof["heading_page"] == 9
    assert proof["statement_cells"]["net_profit"]["current"] == "-10,234.56"


@pytest.mark.parametrize(("old", "new"), [
    ("□是 ☑否", "☑是 □否"),
    ("☑否", "□否"),
    ("财务指标", "财务指标另有追溯调整"),
    ("合并年初到报告期末利润表", "母公司年初到报告期末利润表"),
    ("单位：元", "单位：万元"),
    ("本期发生额  上期发生额", "上期发生额  本期发生额"),
    ("162,348.06", "162,348.08"),
    ("-10,234.56", "10,234.56"),
    ("1.归属于母公司股东的净利润", "3、母公司利润表\n1.归属于母公司股东的净利润"),
])
def test_unproven_current_and_comparative_reports_do_not_establish_a_basis(old, new):
    assert _basis_case(old, new) is None


def test_financial_contents_pin_is_bounded_and_requires_an_actual_matching_section():
    from china_stock_sim.market.disclosure_text import _supplementary_statement_pages

    base = [(n, "正文") for n in range(1, 17)]
    base[2] = (3, "第八节 财务报告 ........ 58")
    seen = []

    def fetch(index):
        seen.append(index + 1)
        return {58: "第八节 财务报告", 63: "3、合并利润表"}.get(index + 1, "数据")

    assert [n for n, _ in _supplementary_statement_pages(base, 196, fetch)] == [63, 64, 65]
    assert seen == list(range(58, 66))
    for title in ("财务报告 ........ 58", "第八节 财务报告 ........ 513"):
        seen.clear()
        base[2] = (3, title)
        assert _supplementary_statement_pages(base, 700, fetch) == []
        assert not seen
    base[2] = (3, "第八节 财务报告 .... 58")
    assert _supplementary_statement_pages(base, 196, lambda _: "参考财务报告") == []


def test_old_issuer_pdf_is_reparsed_locally_and_returns_its_original_title_at_old_cutoff(root, monkeypatch):
    from datetime import timedelta

    from china_stock_sim.market import disclosure_collect, disclosure_text

    current = row(DAY, 122, title="关于" + FULL + "的更正公告")
    revised = row(DAY, 123, title=FULL + "（更正后）")
    original = row(ORIGINAL_DATE, 121, title=SHORT)
    text = {"121": HEAD, "122": CHANGE, "123": HEAD}

    def dispatch(kind, params):
        if kind == "pdf":
            return b"%PDF-" + params["path"].split("/")[-1].split(".")[0].encode()
        found = []
        if params["column"] == "szse":
            if params["stock"]:
                found = [current, revised, original]
            elif requested_day(params) == DAY:
                found = [current, revised]
        return body(found, len(found))

    c = collector(root, fake_source(dispatch, []), parser=lambda raw, _: [text[raw[5:].decode()]])
    extract_current = disclosure_collect.extract

    def legacy(*args):
        data = extract_current(*args)
        (data["financial_context"] or {}).pop("report_cover", None)
        return data

    with monkeypatch.context() as old:
        old.setattr(disclosure_collect, "EXTRACTOR_VERSION", 3)
        old.setattr(disclosure_text, "EXTRACTOR_VERSION", 3)
        old.setattr(disclosure_collect, "extract", legacy)
        c.run(**CASE)

    late = datetime.fromisoformat(NOW) + timedelta(seconds=20)
    calls = []
    c = collector(root, fake_source(dispatch, calls), parser=lambda raw, _: [text[raw[5:].decode()]])
    c.clock = lambda: late
    c.run(**CASE)
    assert not [kind for kind, _ in calls if kind == "pdf"]

    def record(when):
        result = c.store.query(code=CODE, start="2025-07-06", end=NOW[:10], cutoff=when)
        return next(v for v in result.data["notices"] if v["document_id"] == "cn:121")

    old, new = record(NOW), record(late.isoformat())
    assert old["title"] == SHORT and "title_source" not in old
    assert (new["catalog_title"], new["title"]) == (SHORT, FULL)
    assert old["observation_id"] == new["observation_id"]
    assert old["document"]["pdf"] == new["document"]["pdf"]
