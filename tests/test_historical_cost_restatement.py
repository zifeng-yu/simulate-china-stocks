"""Issuer and independent CPA evidence for an historical cost/expense reclassification."""

from copy import deepcopy

import pytest

from china_stock_sim.market.disclosure_restatement import verify_attestation
from china_stock_sim.market.disclosure_text import extract

ISSUER = "示例科技股份有限公司"
SHORT = "示例科技"
YEARS = "2021年度、2022年度"
TITLE = "示例科技：关于前期会计差错更正的公告"
AUDITOR = "示例会计师事务所（特殊普通合伙）"
AUDIT = "重要前期差错更正情况的鉴证报告"
APPENDIX = "关于重要前期差错更正情况的说明"
HEAD = "项目2022年度2021年度"
AMOUNTS = (
    "营业收入不影响不影响营业成本-2,345.12-1,234.56研发费用+2,345.12+1,234.56净利润不影响不影响"
)
ANNOUNCEMENT = [
    "证券代码：600001证券简称："
    + SHORT
    + "公告编号：2026-099"
    + ISSUER
    + "关于前期会计差错更正的公告"
    "不影响公司各期净利润、净资产及现金流量，仅对研发费用、营业成本等报表项目的列报分类产生影响。"
    "采用追溯重述法调整"
    + YEARS
    + "财务报表相关项目。本次会计差错更正对公司"
    + YEARS
    + "合并财务报表相关项目的影响如下",
    "（一）对合并利润表的影响" + HEAD + AMOUNTS + "营业利润不影响不影响利润总额不影响不影响"
    "少数股东损益不影响不影响归属于母公司所有者的净利润不影响不影响"
    "营业成本调减、研发费用调增，两者金额相等，对营业利润、利润总额、净利润均无影响"
    "（二）对合并资产负债表的影响不影响资产、负债及所有者权益各项目，对合并资产负债表无影响"
    "不影响现金流量表各项目，对合并现金流量表无影响"
    "（四）对母公司利润表的影响" + HEAD + AMOUNTS,
    "（五）对主要财务指标的影响" + HEAD + "基本每股收益不影响不影响稀释每股收益不影响不影响"
    "加权平均净资产收益率不影响不影响毛利率+0.30个百分点+0.10个百分点研发费用率+0.30个百分点+0.10个百分点"
    "三、对公司的影响六、会计师事务所意见" + AUDITOR + "出具了《" + ISSUER + AUDIT + "》，认为"
    "《企业会计准则第28号》适用。特此公告。" + ISSUER + "董事会2026年12月4日",
]
ATTESTED = [
    "目录一、" + AUDIT + "……第1—2页二、" + APPENDIX + "……第3—5页",
    AUDIT + ISSUER + "全体股东：",
    "五、鉴证结论我们认为，如实反映了对"
    + SHORT
    + "公司"
    + YEARS
    + "财务报表的重要差错更正情况。"
    + AUDITOR
    + "中国注册会计师：",
    ISSUER
    + APPENDIX
    + "涉及"
    + YEARS
    + "的合并及母公司财务报表。公司采用追溯重述法将"
    + YEARS
    + "相关成本调整至研发费用，相应调减营业成本，调整金额分别为1,234.56元、2,345.12元。"
    "该更正情况属于损益类科目之间的列报调整，对营业收入、净利润及资产、负债、所有者权益均无影响。",
]


def audit_table(scope):
    lines = ["对" + scope + "利润表的影响"]
    for year, delta in (("2021", "1234.56"), ("2022", "2345.12")):
        from decimal import Decimal

        n = Decimal(delta)
        lines.extend(
            [
                year + "年度",
                "项目 调整前金额 调整金额 调整后金额",
                "营业收入 15000.00 15000.00",
                f"营业成本 5000.00 -{n} {5000 - n:.2f}",
                f"研发费用 1000.00 {n} {1000 + n:.2f}",
                "净利润 3500.00 3500.00",
            ]
        )
        if scope == "合并":
            lines.extend(
                ["归属于母公司所有者的净利润 2500.00 2500.00", "少数股东损益 1000.00 1000.00"]
            )
    return "\n".join(lines)


ATTESTED.extend([audit_table("合并"), audit_table("母公司")])


def context(pages):
    return extract(pages, TITLE, "CORRECTION")["financial_context"]


def test_reclassification_requires_two_distinct_originals_and_reports_changed_margins():
    c = context(ANNOUNCEMENT)
    proposal = c["cost_reclassification"]
    assert c["review_reason"] == "MULTIPLE_PERIODS" and c["period_end"] is None
    assert "historical_only" not in c
    assert proposal["years"] == ["2021", "2022"]
    assert proposal["reported_rate_changes_pp"] == {"2022": "0.30", "2021": "0.10"}
    assert verify_attestation(ATTESTED, proposal)


@pytest.mark.parametrize(
    ("page", "old", "new"),
    [
        (0, "仅对研发费用", "还对研发费用"),
        (0, "现金流量", "金融资产"),
        (1, "利润总额不影响不影响", "利润总额不影响-100"),
        (1, "研发费用+2,345.12", "研发费用+3,345.12"),
        (1, HEAD, "项目2020年度2021年度"),
        (1, "不影响现金流量表各项目", "影响现金流量表各项目"),
        (2, "重要前期", "其他前期"),
        (2, "毛利率+0.30", "毛利率+0.25"),
        (2, "特此公告", "2026年上半年营业收入更正。特此公告"),
        (2, "特此公告", "本期净利润调减。特此公告"),
        (2, "特此公告", "尚待确定。特此公告"),
        (2, "董事会2026", "董事会2022"),
    ],
)
def test_issuer_missing_or_conflicting_evidence_remains_unconfirmed(page, old, new):
    pages = list(ANNOUNCEMENT)
    assert old in pages[page]
    pages[page] = pages[page].replace(old, new)
    assert "cost_reclassification" not in context(pages)


@pytest.mark.parametrize(
    ("page", "old", "new"),
    [
        (0, "第1—2页", "第1—3页"),
        (2, SHORT + "公司", "其他公司"),
        (2, "2022年度", "2020年度"),
        (2, "五、鉴证结论", "五、保留意见"),
        (2, AUDITOR, "另一家会计师事务所"),
        (2, "如实反映", "不能反映"),
        (3, "2,345.12元", "2,345.00元"),
        (3, "营业收入、净利润", "营业成本、费用"),
        (3, ISSUER, "异地股份有限公司"),
    ],
)
def test_unrelated_or_qualified_opinion_does_not_authorize_an_exclusion(page, old, new):
    pages = deepcopy(ATTESTED)
    assert old in pages[page]
    pages[page] = pages[page].replace(old, new)
    assert not verify_attestation(pages, context(ANNOUNCEMENT)["cost_reclassification"])


def test_separate_substantive_citation_is_preserved_instead_of_skipped_with_standards():
    pages = list(ANNOUNCEMENT)
    pages[2] = pages[2].replace("特此公告", "详见《另行披露的更正公告》。特此公告")
    assert context(pages)["cost_reclassification"]["referenced_titles"] == ["另行披露的更正公告"]


def test_alternate_headings_order_terms_and_paginated_auditor_opinion():
    first, body, last = ANNOUNCEMENT
    first = first.replace("采用追溯重述法调整", "按照追溯重述法对").replace(
        "财务报表相关项目。", "财务报表进行重述。"
    )
    first = first.replace("本次会计差错更正对公司", "此次差错更正涉及").replace(
        "相关项目的影响如下", "调整情况如下"
    )
    first = first.replace(
        "仅对研发费用、营业成本等报表项目的列报分类产生影响",
        "仅营业成本、研究开发费用之间的重新分类",
    )
    first = first.replace(
        "不影响公司各期净利润、净资产及现金流量", "各期净利润、净资产和现金流量均没有影响"
    )
    body = body.replace("（一）对合并利润表的影响", "合并利润表调整明细：").replace(
        "（二）", "（七）"
    )
    group, parent = body.split("（四）对母公司利润表的影响")
    body = (
        "母公司单体利润表调整情况："
        + parent
        + "合并利润表调整明细："
        + group.split("合并利润表调整明细：")[1]
    )
    last = last.replace("（五）对主要财务指标的影响", "主要财务比率调整情况：").replace(
        "六、会计师事务所意见", "审计机构意见："
    )
    first, body, last = (
        text.replace("示例科技", "华新制造")
        .replace("2021年度", "2018年度")
        .replace("2022年度", "2019年度")
        for text in (first, body, last)
    )
    incoming = [first, body[:52], body[52:] + last]
    proposal = extract(incoming, TITLE.replace("示例科技", "华新制造"), "CORRECTION")[
        "financial_context"
    ]["cost_reclassification"]
    assert proposal["years"] == ["2018", "2019"] and proposal["short_name"] == "华新制造"
    audit = [
        text.replace("示例科技", "华新制造")
        .replace("2021年度", "2018年度")
        .replace("2022年度", "2019年度")
        for text in ATTESTED
    ]
    audit = [
        audit[0].replace("第1—2页", "第1页").replace("第3—5页", "第2—4页"),
        audit[1] + audit[2],
        *audit[3:],
    ]
    assert verify_attestation(audit, proposal)


@pytest.mark.parametrize(
    ("scope", "before", "after"),
    [
        ("合并", "-1234.56", "-1234.55"),
        ("母公司", "-2345.12", "-2346.12"),
        ("合并", "3765.44", "3764.44"),
        ("合并", "15000.00 15000.00", "15000.00 15000.01"),
        ("母公司", "3500.00 3500.00", "3500.00 3501.00"),
        ("合并", "2021年度", "2019年度"),
        ("母公司", "研发费用", "其他费用"),
        ("合并", "项目 调整前金额 调整金额 调整后金额", "项目 调整后金额 调整金额 调整前金额"),
    ],
)
def test_attached_financial_tables_refuse_missing_conflicting_or_reordered_cells(
    scope, before, after
):
    audit = list(ATTESTED)
    index = 4 if scope == "合并" else 5
    assert before in audit[index]
    audit[index] = audit[index].replace(before, after, 1)
    assert not verify_attestation(audit, context(ANNOUNCEMENT)["cost_reclassification"])


def test_missing_required_page_and_explicit_current_impact_fail_closed():
    proposal = context(ANNOUNCEMENT)["cost_reclassification"]
    for audit in (
        [*ATTESTED[:4], "", ATTESTED[5]],
        [*ATTESTED[:5]],
        [*ATTESTED[:-1], ATTESTED[-1] + "\n上述调整亦影响本期净利润。"],
    ):
        assert not verify_attestation(audit, proposal)


def test_conflicting_additional_issuer_line_does_not_authorize_an_exclusion():
    pages = list(ANNOUNCEMENT)
    pages[1] = pages[1].replace("少数股东损益", "销售费用+2.10+5.25少数股东损益")
    assert "cost_reclassification" not in context(pages)


def test_public_collection_binds_only_named_companion_and_retries_missing_source(tmp_path):
    import json
    from datetime import datetime

    from test_disclosure_data import CASE, DAY, NOW, body, row

    from china_stock_sim.market.disclosure_collect import DisclosureCollector
    from china_stock_sim.market.disclosure_store import DisclosureStore
    from china_stock_sim.market.evidence import evidence_manifest
    from china_stock_sim.market.repository import MarketRepository

    repo = MarketRepository(tmp_path)
    repo.put(
        "calendar",
        [
            {"date": f"2026-11-{d}", "is_trading_day": str(int(d not in (21, 22)))}
            for d in range(17, 25)
        ],
        {"provider": "fixture", "fetched_at": "2026-11-17T08:00:00+08:00"},
    )
    original = {**row(DAY, 11, sse=True, title=TITLE), "secCode": "600001", "orgId": "9900011111"}
    support = {
        **original,
        "announcementId": "12",
        "announcementTitle": SHORT + "：" + AUDIT,
        "adjunctUrl": f"finalpage/{DAY}/12.pdf",
    }
    other = {
        **support,
        "announcementId": "13",
        "announcementTitle": "其他审计机构的一般鉴证意见",
        "adjunctUrl": f"finalpage/{DAY}/13.pdf",
    }
    current = datetime.fromisoformat(NOW)
    attached = False
    requests = []

    def source(kind, params, timeout, *, max_bytes=None):
        if kind == "issuers":
            data = {"stockList": [{"code": "600001", "orgId": "9900011111"}]}
        elif kind == "pdf":
            path = params["path"]
            requests.append(path)
            if path == original["adjunctUrl"]:
                return b"%PDF-issuer", current.isoformat(), "isolated"
            if path != support["adjunctUrl"]:
                pytest.fail("unrelated audit document downloaded")
            if not attached:
                raise ValueError("isolated temporary attachment unavailable")
            return b"%PDF-cpa", current.isoformat(), "isolated"
        else:
            assert kind == "cninfo"
            start, end = params["seDate"].split("~")
            rows = (
                [original, support, other]
                if params["column"] == "sse" and start <= DAY <= end
                else []
            )
            data = body(rows, len(rows))
        return json.dumps(data).encode(), current.isoformat(), "isolated"

    def collect():
        return DisclosureCollector(
            tmp_path,
            transport=source,
            clock=lambda: current,
            sleeper=lambda _: None,
            parser=lambda raw, seconds: (
                [s.replace("董事会2026年12月4日", "董事会2026年11月20日") for s in ANNOUNCEMENT]
                if raw == b"%PDF-issuer"
                else ATTESTED
            ),
        ).run(**CASE)

    first = collect()
    store = DisclosureStore(tmp_path)
    assert first["state"] == "PARTIAL", first

    def projection():
        return store.query(market="SH", start=DAY, end=DAY, cutoff=current)

    assert [r["document"] for r in projection().data["notices"]] == [None]
    attached = True
    from datetime import timedelta

    current += timedelta(minutes=16)
    final = collect()
    assert final["state"] == "COMPLETE", final
    assert requests == [original["adjunctUrl"], support["adjunctUrl"], support["adjunctUrl"]]
    result = projection()
    assert result.ready and len(result.data["notices"]) == 1
    document = result.data["notices"][0]["document"]
    ctx = document["financial_context"]["historical_only"]
    source_ref = store.repo.read_validated_raw(ctx["attestation_ref"])
    assert (
        source_ref["document_id"] == "cn:12" and source_ref["coverage_ref"] == ctx["coverage_ref"]
    )
    manifest = evidence_manifest(store.repo, [], observation_ids=result.observation_ids)
    companion_path = source_ref["disclosure_blob"]["_evidence_ref"]["path"]
    assert {companion_path, document["pdf"]["_evidence_ref"]["path"]} <= {
        p["path"] for p in manifest["files"]
    }
    assert collect()["state"] == "UNCHANGED" and len(requests) == 3
    (tmp_path / companion_path).unlink()
    assert projection().state == "CORRUPT"
    with pytest.raises(ValueError):
        evidence_manifest(store.repo, [], observation_ids=result.observation_ids)
    current += timedelta(minutes=16)
    assert collect()["state"] == "COMPLETE" and requests[-1] == support["adjunctUrl"]
    assert projection().ready
    # A later sealed revision naming the wrong issuer deactivates the old companion.
    from china_stock_sim.market.disclosure_catalog import normal_page, page_params
    from china_stock_sim.market.disclosure_restatement import attestation_route

    known_at = current
    current += timedelta(minutes=2)
    notice = projection().data["notices"][0]

    def publish(replacements):
        data = body([original, *replacements], 1 + len(replacements))
        page = normal_page(data, "cninfo", "SH", DAY, DAY, 1)
        raw = {
            "provider": "cninfo",
            "fetched_at": current.isoformat(),
            "raw_text": json.dumps(data),
            "params": page_params("cninfo", "SH", DAY, DAY, 1),
            "page_signature": page["signature"],
        }
        page_ref = store.repo.save_raw(raw)
        checked = store.repo.save_raw(
            {**raw, "fetched_at": (current + timedelta(seconds=1)).isoformat()}
        )
        return store.publish_catalog(
            "SH",
            DAY,
            DAY,
            [page_ref],
            [page],
            [checked],
            source="cninfo",
            fetched_at=raw["fetched_at"],
            available_at=(current + timedelta(seconds=1)).isoformat(),
        )

    cases = (
        [{**support, "orgId": "9900011112"}],
        [support, {**support, "announcementId": "14"}],
        [{**support, "adjunctUrl": "invalid route"}],
        [],
    )
    for replacements in cases:
        publish(replacements)
        current += timedelta(minutes=2)
        assert projection().data["notices"][0]["document"] is None
        with pytest.raises(ValueError, match="唯一"):
            attestation_route(
                store, notice, document["financial_context"]["cost_reclassification"], current
            )
    assert store.query(market="SH", start=DAY, end=DAY, cutoff=known_at).data["notices"][0][
        "document"
    ]
