"""Cross-check a signed correction, revised statements and mixed-page assurance report."""

import re
from datetime import date
from decimal import Decimal

from china_stock_sim.market.disclosure_restatement import SCAN_RULE

OPINION_RULE = "multi-period-opinion-1"
REPORT = "前期重大会计差错更正专项说明的审核报告"
PERIOD = r"20\d\d年(?:一季度|半年度|三季度|度)"
NUMBER = r"[^《》（）]{1,12}专审字\[20\d\d\]第\d+号"
AMOUNT = r"(-?\d{1,3}(?:,\d{3})*\.\d{2})"
ISSUER = r"([\u4e00-\u9fffA-Za-z0-9]{2,45}股份有限公司)"
AFFIRMATION = "如实反映了公司前期会计差错的更正情况"


def _uncontradicted(text):
    # An audit procedure describes the risk under review, not a finding.
    text = text.replace("是否不存在重大错报获取合理保证", "")
    return text.count("如实反映") == 1 and not re.search(
        r"(?:未|不|没有)(?:按|能|予|遵守|遵循|满足|依照|符合|执行|依据|达到)|"
        r"无法|并非|并未|保留意见|否定意见|撤回|撤销|重大错报|重大差异|"
        r"不一致|不属实|不再适用|补充(?:核查|核实|核验|鉴证|结论)|更正(?:上述|原)结论|"
        r"除(?:上述|以下|下述|所述|本报告)[^。；]{0,60}外",
        text,
    )


def _affirmative_report(pages, issuer):
    # “发表鉴证结论” in the scope is insufficient. Require an affirmative
    # conclusion itself, with the same subject on both sides of the assertion.
    text = "".join(pages)
    heading = r"(?:^|[。；、.])鉴证结论[：:]?"
    if not _uncontradicted(text) or sum(len(re.findall(heading, page)) for page in pages) != 1:
        return False
    direct = heading + AFFIRMATION + r"(?=[。.]|$)"
    formal = (
        heading + r"我们认为[，,]([\u4e00-\u9fffA-Za-z0-9]{2,45})编制[^。；《》]?"
        r"《前期重大差错更正专项说明》[已己]?按照[^。；]{1,200}规定编制[，,]"
        r"如实反映了\1前期会计差错的更正情况[。.]"
    )
    if any(re.search(direct, page) for page in pages):
        return True
    match = re.search(formal, text)
    return bool(match and match[1] in issuer)


def opinion_current(payload):
    if not isinstance(payload, dict):
        return False
    context = payload.get("financial_context")
    if context is not None and not isinstance(context, dict):
        return False
    fact = (context or {}).get("multi_statement")
    review = payload.get("mixed_report")
    return all(item is None or isinstance(item, dict) and item.get("opinion_rule") == OPINION_RULE
               for item in (fact, review))


def _effects(section):
    effects = {}
    for name in ("合并资产负债表", "合并利润表", "合并现金流量表"):
        unchanged = name + "会计差错更正对" + name + "没有影响" in section
        table = name + "项目" in section
        if unchanged == table:
            return None
        effects[name] = "UNCHANGED" if unchanged else "ADJUSTED"
    if effects["合并利润表"] == "ADJUSTED":
        rows = re.findall("归属于母公司股东的净利润" + AMOUNT * 3 + r"(?!\d)", section)
        if len(rows) != 1:
            return None
        before, change, after = [Decimal(v.replace(",", "")) for v in rows[0]]
        if before + change != after:
            return None
        effects["parent_profit_yuan"] = [str(v) for v in (before, change, after)]
    return effects


def statement(text):
    cover = re.match(r"证券代码[：:](\d{6})证券简称[：:].{1,12}公告编号[：:]\d{4}-\d+" +
                     ISSUER + "关于前期会计差错更正及追溯调整的公告", text)
    if (not cover or "采用追溯重述法" not in text or not _uncontradicted(text)
            or not re.search(r"(?:。|规定编制[，,])" + AFFIRMATION + r"[。.]", text)):
        return None
    issuer = cover[2]
    signed = re.search(re.escape(issuer) + r"董事会(20\d\d)年(\d{1,2})月(\d{1,2})日$", text)
    numbers = re.findall("《" + re.escape(issuer) + REPORT + "》（(" + NUMBER + ")）", text)
    if (not signed or len(numbers) != 1 or "[" + signed[1] + "]" not in numbers[0]
            or re.search("业绩预告|业绩快报|本期|本年度|本季度|本报告期|保留意见|无法表示|否定意见|尚未|预计|其他期间|当期|另行调整|无法判断|并未|未能确定|业绩上调|业绩下调", text)):
        return None
    try:
        day = date(*map(int, signed.groups())).isoformat()
    except ValueError:
        return None
    parts = re.split("更正事项对(" + PERIOD + ")财务报表的影响", text)
    periods = parts[1::2]
    if (len(set(periods)) != len(periods) or len(periods) < 2
            or set(re.findall(PERIOD, text)) != set(periods)
            or any(p[:4] >= signed[1] for p in periods)
            or any(y >= signed[1] for y in re.findall(r"(20\d\d)年(?:第.季度|半年|12月31日|财务报表|净利润)", text))):
        return None
    effects = {p: _effects(s) for p, s in zip(periods, parts[2::2], strict=True)}
    if not all(effects.values()):
        return None
    return dict(issuer=issuer, code=cover[1], signed=day, number=numbers[0], periods=effects,
                opinion_rule=OPINION_RULE)


def mixed_report(native, scanned):
    if not 5 <= len(native) == len(scanned) < 16 or any(len(p) >= 16000 for p in native + scanned):
        return None
    first = "".join(native[0].split())
    cover = re.match(ISSUER + REPORT + "(" + NUMBER + ")", first)
    if not cover:
        return None
    pages = ["".join((p if p.strip() else o).split()) for p, o in zip(native, scanned, strict=True)]
    text = "".join(pages)
    if (not all(pages) or cover[1] + "全体股东" not in text or not _affirmative_report(pages, cover[1])
            or re.search("本年度|业绩预告", text)):
        return None
    ends = re.findall(r"截止(20\d\d)年12月31日", text)
    years = sorted(set(re.findall(r"更正事项对(20\d\d)年度财务报表的影响", text)))
    if (not years or ends != [years[-1]]
            or any(p[:4] > years[-1] for p in re.findall(PERIOD, text))):
        return None
    return dict(issuer=cover[1], number=cover[2], years=years, opinion_rule=OPINION_RULE,
                scanned_pages=[i for i, p in enumerate(native, 1) if not p.strip()])


def reconcile(rows, coverage):
    """Only enrich verified projections. Existing strategy guards still decide eligibility."""
    for notice in rows:
        if not opinion_current(notice.get("document")):
            continue
        fact = (notice["document"].get("financial_context") or {}).get("multi_statement")
        if (not fact or notice["date"] != fact.get("signed") or notice["code"][2:] != fact.get("code")
                or not isinstance(fact.get("issuer"), str) or not isinstance(fact.get("number"), str)
                or not isinstance(fact.get("periods"), dict)):
            continue
        group = [r for r in rows if r["date"] == notice["date"] and r["category"] == "CORRECTION"]
        members = {i for c in coverage if c["payload"].get("complete") for i in c["payload"]["member_ids"]}
        if (len(group) != 3 or len({r["document_id"] for r in group}) != 3
                or len({r["observation_id"] for r in group}) != 3):
            continue
        if any(r.get("explicit_related") or r["observation_id"] not in members
               or r["code"] != notice["code"]
               or not opinion_current(r.get("document"))
               or r["document"].get("extractor_version") != 8
               or any(r["document"].get(k) != r[k] for k in ("document_id", "date", "code"))
               or r["document"].get("fields") != {} or r["document"].get("period_end")
               or r["document"].get("catalog_observation_id") != r["observation_id"]
               or r["source"] != notice["source"] for r in group):
            continue
        reports = [r for r in group if r["title"] == fact["issuer"] + REPORT]
        revised = [r for r in group if re.fullmatch(r"更正后的(?:" + PERIOD + "、)+" + PERIOD +
                                                   "财务报表及附注", r["title"])]
        if len(reports) != 1 or len(revised) != 1 or notice in reports + revised:
            continue
        review = reports[0]["document"].get("mixed_report") or {}
        title = revised[0]["title"]
        years = sorted(p[:4] for p in fact["periods"] if p.endswith("年度") and "半年" not in p)
        hashes = sorted(r["document"].get("pdf", {}).get("_evidence_ref", {}).get("sha256", "") for r in group)
        if (reports[0]["document"].get("scan_rule") != SCAN_RULE
                or not years or review.get("years") != years or review.get("number") != fact["number"]
                or review.get("issuer") != fact["issuer"] or len(set(hashes)) != 3
                or not all(re.fullmatch("[0-9a-f]{64}", h) for h in hashes)
                or sorted(re.findall(PERIOD, title)) != sorted(fact["periods"])
                or not "".join(revised[0]["document"].get("source_excerpt", "").split()).startswith(
                    fact["issuer"] + title)
                or any(len([r for r in rows if r["title"] == member["title"]]) != 1 for member in group)):
            continue
        for r in group:
            doc = r["document"]
            scope = dict(years=sorted({p[:4] for p in fact["periods"]}), paired_sha256=hashes,
                         report_number=fact["number"], referenced_titles=[a["title"] for a in group if a != r])
            r["document"] = {**doc, "financial_context": {**(doc.get("financial_context") or {}),
                                                         "historical_only": scope}}
