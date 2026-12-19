"""No historical classification without two complete, independently identified originals."""
from copy import deepcopy

import pytest

from china_stock_sim.market.disclosure_restatement import (
    SCAN_RULE,
    allocation_groups,
    allocation_statement,
    historical_allocation,
    scan_identifiers,
)

ISSUER = "示例股份有限公司"
AUDITOR = "示例会计师事务所（特殊普通合伙）"
NUMBER = "示例专字（2026）第123号"
NOTICE = (f"证券代码：600001证券简称：示例公告编号：2026-123{ISSUER}关于前期会计差错更正的公告"
          "采用追溯重述法2022年度合并报表调整如下2022年度母公司报表调整如下"
          "对财务报表对应项目进行追溯调整审议通过了《关于前期会计差错更正的议案》"
          f"会计师事务所的鉴证结论{AUDITOR}对《{ISSUER}前期会计差错更正专项说明》出具了相关鉴证报告"
          f"【{NUMBER}】{ISSUER}董事会2026年12月15日")
SCOPE = {"adjustment_year": "2022", "adjustment_tables": ["2022"], "explicit_no_impact": ["2023"]}
SCAN = [f"关于{ISSUER}前期会计差错更正的专项鉴证报告{NUMBER}", "",
        f"鉴证结论经核查，我们没有发现专项说明在所有重大方面存在不一致。{ISSUER}前期会计差错更正专项说明",
        "并对2022年度、2023年度的合并财务报表相关数据进行追溯调整",
        "2022年度合并报表调整如下2023年度合并报表调整如下",
        f"本专项说明业经{ISSUER}董事会于2026年12月14日批准对外报出"]


@pytest.mark.parametrize("risk", ["本年度", "另有调整", "2026年半年度", "保留意见", "业绩预告"])
def test_scope_guards(risk):
    assert allocation_statement(NOTICE, SCOPE)
    assert not allocation_statement(NOTICE.replace("采用", risk + "采用"), SCOPE)
    assert not scan_identifiers([*SCAN[:-1], "2026年度净利润增加" + SCAN[-1]])
    assert not scan_identifiers(SCAN[:-1])
    assert not scan_identifiers([*SCAN[:3], "", *SCAN[4:]])
    assert not scan_identifiers([*SCAN[:3], "业绩预告", *SCAN[3:]])


def test_directory_identity_and_both_originals():
    rows = []
    for index, title in enumerate(["示例关于前期会计差错更正的公告", AUDITOR+"关于示例前期会计差错更正专项鉴证报告"]):
        for source in ("cninfo", "sse"):
            key = source + str(index)
            doc = dict(code="SH600001", date="2026-12-15", document_id=key, catalog_observation_id=key,
                       extractor_version=7, fields={}, pdf={"_evidence_ref": {"sha256": str(index)*64}},
                       parse_state="NO_TEXT" if index else "TEXT_ONLY")
            if index:
                doc["scan_identifiers"] = scan_identifiers(SCAN)
                doc["scan_rule"] = SCAN_RULE
            else:
                doc["financial_context"] = {"allocation_statement": allocation_statement(NOTICE, SCOPE)}
            rows.append(dict(code=doc["code"], date=doc["date"], document_id=key, observation_id=key,
                             title=title, category="CORRECTION", possible_same_announcement=title,
                             source=source, document=doc))
    directory = {"provider": "cninfo", "payload": {"member_ids": ["cninfo0", "cninfo1"]}}
    assert len(historical_allocation(rows, directory)) == 2
    assert not historical_allocation(rows[:-1], directory)
    other = deepcopy(rows)
    for i, row in enumerate(other):
        doc = row["document"]
        row["observation_id"] = doc["catalog_observation_id"] = row["observation_id"] + "b"
        row["document_id"] = doc["document_id"] = row["document_id"] + "b"
        doc["pdf"]["_evidence_ref"]["sha256"] = str(2 + i//2)*64
        if i < 2:
            doc["financial_context"]["allocation_statement"]["report_number"] = "second"
        else:
            doc["scan_identifiers"]["report_number"] = "second"
        if i % 2:
            row["title"] = " " + row["title"].replace("（", "(").replace("）", ")")
    full = deepcopy(directory)
    full["payload"]["member_ids"].extend(["cninfo0b", "cninfo1b"])
    assert len(allocation_groups(rows + other, full)) == 2
    assert not allocation_groups(rows + other[:-1], full)
    other[1]["title"] += "修订"
    assert not allocation_groups(rows + other, full)
    for field, value in (("explicit_related", ["other"]), ("document", None), ("date", "2026-12-14")):
        changed = deepcopy(rows)
        changed[0][field] = value
        assert not historical_allocation(changed, directory)
    changed = deepcopy(rows)
    changed[1]["document"]["pdf"]["_evidence_ref"]["sha256"] = "f"*64
    assert not historical_allocation(changed, directory)
    for row in rows[2:]:
        row["document"]["scan_identifiers"]["report_number"] = "different"
    assert not historical_allocation(rows, directory)


def test_governance_titles_with_issuer_and_version_do_not_hide_financial_changes():
    from china_stock_sim.market.disclosure_catalog import classify

    for name in ("湖南海利化工股份有限公司独立董事年报工作制度（2026年12月修订）",
                 "电投水电年报信息披露重大差错责任追究管理办法（2026年修订）",
                 "湖南海利化工股份有限公司董事会审计委员会年报工作规程（2026年12月修订）",
                 "示例：董事会审计委员会年报工作规程(2026年修订)"):
        assert classify(name) == "OTHER"
        assert classify(name + "暨年报更正公告") == "CORRECTION"
        assert classify("更正公告：" + name) == "CORRECTION"
        assert classify("撤回" + name) == "WITHDRAWAL"
        assert classify("风险警示" + name) == "RISK"


@pytest.mark.parametrize("feed", ["cninfo", "sse"])
def test_same_feed_requires_both_verified_directories_and_exact_originals(feed):
    rows = []
    for index, title in enumerate(["示例关于前期会计差错更正的公告", AUDITOR+"关于示例前期会计差错更正专项鉴证报告"]):
        for source in ("cninfo", "sse"):
            key = source + str(index)
            doc = dict(code="SH600001", date="2026-12-15", document_id=key, catalog_observation_id=key,
                       extractor_version=7, fields={}, pdf={"_evidence_ref": {"sha256": str(index)*64}},
                       parse_state="NO_TEXT" if index else "TEXT_ONLY")
            if index:
                doc["scan_identifiers"] = scan_identifiers(SCAN)
                doc["scan_rule"] = SCAN_RULE
            else:
                doc["financial_context"] = {"allocation_statement": allocation_statement(NOTICE, SCOPE)}
            rows.append(dict(code=doc["code"], date=doc["date"], document_id=key, observation_id=key,
                             title=title, category="CORRECTION", possible_same_announcement=title,
                             source=source, document=doc))
    rows = [row for row in rows if row["source"] == feed]
    rows[1]["document"]["financial_context"] = {"review_reason": "OCR_REVIEW_REQUIRED"}
    for row in rows:
        row["possible_same_announcement"] = None
    directory = dict(provider=feed, code="SH", payload=dict(complete=True, source_rows=2,
                     member_ids=[r["observation_id"] for r in rows]))
    issuer = dict(deepcopy(directory), code="SH600001")

    def check(group):
        return historical_allocation(group, directory, issuer=issuer)

    from unittest.mock import Mock

    from china_stock_sim.market.disclosure_store import DisclosureStore

    assert len(check(rows)) == 2
    directory["id"] = "verified-daily"
    issuer["payload"].update(start="2025-08-01", date="2026-12-16")
    store = Mock()
    store.current_coverage.return_value = directory
    proof = []
    result = DisclosureStore._allocation_pairs(store, deepcopy(rows), "2026-12-16", proof, [issuer])
    assert proof == ["verified-daily"]
    assert len(result) == 2
    for row in result:
        assert "confirmed_catalog_aliases" not in row
        scope = row["document"]["financial_context"]["historical_only"]
        assert scope["paired_sha256"] == ["0" * 64, "1" * 64]
        assert scope["paired_observation_id"] != row["observation_id"]
    def project(group):
        proof = []
        selected = DisclosureStore._allocation_pairs(store, deepcopy(group), "2026-12-16", proof, [issuer])
        return [row for row in selected if ((row.get("document") or {}).get("financial_context")
                or {}).get("historical_only")]

    unrelated = dict(observation_id="unrelated", date="2026-01-01", category="REPORT", explicit_related=["earlier"])
    assert len(project(rows + [unrelated])) == 2
    for ref in ([rows[0]["document_id"]], rows[1]["observation_id"], {"id": rows[1]["document_id"]},
                [{"announcementId": rows[0]["document_id"]}], {"document_id": rows[0]["document_id"]}):
        assert not project(rows + [dict(unrelated, explicit_related=ref)])
    for ref in ([{"id": "unknown"}], {"unexpected": "other"}, ["unrelated"], None):
        separate = dict(unrelated, date=rows[0]["date"], category="CORRECTION",
                        title="关于公司章程信息更正的公告", explicit_related=ref, source=feed)
        assert len(project(rows + [separate])) == 2
        assert not project(rows + [dict(separate, title=rows[1]["title"])])
    for rule in (None, "previous"):
        bad = deepcopy(rows)
        bad[1]["document"]["scan_rule"] = rule
        assert not project(bad)
    extra = deepcopy(rows)
    for i, row in enumerate(extra):
        doc = row["document"]
        row["document_id"] = doc["document_id"] = "new" + str(i)
        row["observation_id"] = doc["catalog_observation_id"] = "newid" + str(i)
        doc["pdf"]["_evidence_ref"]["sha256"] = str(i + 2) * 64
        claim = doc["scan_identifiers"] if i else doc["financial_context"]["allocation_statement"]
        claim["report_number"] = "second"
        for view in (issuer, directory):
            view["payload"]["member_ids"].append(row["observation_id"])
            view["payload"]["source_rows"] += 1
    matched = project(rows + extra)
    assert len(matched) == 4
    assert [r["document"]["financial_context"]["historical_only"]["report_number"]
            for r in matched] == [NUMBER, NUMBER, "second", "second"]
    assert not project(rows + extra[:1])
    bad = deepcopy(extra)
    bad[0]["document"]["pdf"] = rows[0]["document"]["pdf"]
    assert not project(rows + bad)
    bad = deepcopy(extra)
    bad[0]["document"]["financial_context"]["allocation_statement"]["report_number"] = NUMBER
    bad[1]["document"]["scan_identifiers"]["report_number"] = NUMBER
    assert not project(rows + bad)
    for view in (issuer, directory):
        del view["payload"]["member_ids"][2:]
        view["payload"]["source_rows"] = 2
    store.current_coverage.return_value = None
    assert DisclosureStore._allocation_pairs(store, deepcopy(rows), "2026-12-16", [], [issuer]) == rows
    assert not check(rows[:1])
    assert not check(rows + [rows[0]])
    for view in (issuer, directory):
        view["payload"]["complete"] = False
        assert not check(rows)
        view["payload"]["complete"] = True
        member = view["payload"]["member_ids"].pop()
        assert not check(rows)
        view["payload"]["member_ids"].append(member)
    for key, value in (("issuer", "其他公司"), ("report_number", "其他编号"), ("table_years", ["2026"])):
        bad = deepcopy(rows)
        bad[1]["document"]["scan_identifiers"][key] = value
        assert not check(bad)
    bad = deepcopy(rows)
    bad[0]["explicit_related"] = ["unknown"]
    assert not check(bad)
    bad = deepcopy(rows)
    bad[0]["document"]["pdf"] = bad[1]["document"]["pdf"]
    assert not check(bad)
    issuer["provider"] = "other"
    assert not check(rows)

@pytest.mark.parametrize("separator", ["、", "，", "及", "和"])
def test_ocr_typography_does_not_replace_scope_checks(separator):
    text = "".join(SCAN).replace("（", "(").replace("）", ")").replace("、", separator)
    text = text.replace("鉴证结论经核查，我们没有发现", "鉴证结论:经核验,我们未发现")

    def read(value):
        return scan_identifiers([value[:18], value[18:45], value[45:95], value[95:]])

    assert read(text) == scan_identifiers(SCAN)
    for needle, replacement in [("未发现", "发现"), ("2023年度合并", "2024年度合并"),
                                ("核验", "否定意见"), ("批准对外报出", "暂未批准"),
                                ("专项说明在", "本年度专项说明在")]:
        assert not read(text.replace(needle, replacement))
    assert not scan_identifiers([text] + ["附录"] * 15)

@pytest.mark.parametrize("ending", [
    "未批准对外报出", "尚未批准对外报出", "不予批准对外报出", "批准对外报出。撤销批准",
    "批准对外报出。但经补充核查，我们发现专项说明在所有重大方面存在不一致。",
    "批准对外报出。经核实存在重大差异。", "批准对外报出。无法表示意见",
    "批准对外报出。鉴证结论经核查，我们未发现专项说明在所有重大方面存在不一致。",
])
def test_contradictory_scan_never_authorizes_pairing(ending):
    assert not scan_identifiers(SCAN[:-1] + [SCAN[-1].replace("批准对外报出", ending)])


def test_approval_identity_and_review_synonym():
    assert scan_identifiers([p.replace("经核查", "经核实") for p in SCAN]) == scan_identifiers(SCAN)
    for value in ("2026年2月31日", "2025年12月14日", "待定"):
        assert not scan_identifiers(SCAN[:-1] + [SCAN[-1].replace("2026年12月14日", value)])
    assert not scan_identifiers([p.replace("董事会于", "股东会于") for p in SCAN])


def test_assurance_question_is_not_an_adverse_finding():
    scope = "以对我们是否发现任何事项使我们相信专项说明所述信息与已审财务报表在所有重大方面存在不一致形成结论。"
    pages = [*SCAN[:2], scope + SCAN[2], *SCAN[3:]]
    assert scan_identifiers(pages) == scan_identifiers(SCAN)
    pages[2] = pages[2].replace("以对我们是否发现", "我们发现")
    assert not scan_identifiers(pages)
