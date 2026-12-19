"""Conservative paired evidence for a historical expense reclassification."""

import re
from datetime import date
from decimal import Decimal

SCAN_RULE = "assurance-conclusion-3"

YEARS = r"20\d{2}年度(?:、20\d{2}年度){1,9}"
MONEY = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{2})?"
AUDIT_TITLE = "重要前期差错更正情况的鉴证报告"
STATEMENT_TITLE = "关于重要前期差错更正情况的说明"

UNCERTAIN = r"预计|可能|尚待|尚未|存在不确定|业绩预告|业绩快报|退市风险|保留意见|无法发表|未能|同时影响|亦影响|还影响|另有调整|另行调整|风险警示|否定意见|无法判断|并非|不能确定|不代表|未包括|不含|并非无影响"

CURRENT_CHANGE = (
    r"(?:本期|当期|本年度|本季度|本报告期)(?:的)?(?:营业收入|净利润|经营现金流)(?:增加|减少|调增|调减|重述)"
    r"|(?:增加|减少|调增|调减|改变)(?:公司)?(?:本期|本年度|本季度)(?:的)?(?:营业收入|净利润|经营现金流)"
    r"|(?:亦|也|还|同时|将|会)影响(?:公司)?(?:本期|本年度|本季度|本报告期)(?:的)?(?:营业收入|净利润|经营现金流)"
    r"|(?:净利润|营业收入|净资产|营业利润|利润总额|经营现金流|股东损益)(?:金额|余额)?(?:调增|调减|增加|减少|上调|下调|受损|发生变动)"
    r"|20\d{2}年(?:第?[一二三四1-4]季|半年|前三季|上半年|中期)"
)


def _unique(pattern, text):
    hits = list(re.finditer(pattern, text))
    return hits[0] if len(hits) == 1 else None


def _scalar(value):
    return Decimal(value.replace(",", ""))


def _deltas(text, name, sign, count):
    match = _unique(
        name + r"((?:" + re.escape(sign) + MONEY + r"){" + str(count) + r"})(?![+\-\d.,])", text
    )
    return [_scalar(x) for x in re.findall(MONEY, match[1])] if match else []


def _wording(text):
    # Normalize explicit equivalents, leaving ambiguous, qualified or negated claims intact.
    substitutions = {
        "没有影响": "无影响",
        "未发生变化": "不影响",
        "无变化": "不影响",
        "归属于上市公司股东的净利润": "归属于母公司所有者的净利润",
        "研究开发费用": "研发费用",
        "重新分类": "重分类",
        "归类调整": "列报调整",
        "母公司单体利润表": "母公司利润表",
        "财务比率": "财务指标",
    }
    for old, new in substitutions.items():
        text = text.replace(old, new)
    return text


def _year_list(text):
    return re.findall(r"20\d{2}", text)


def _effect_table(text, subject, first_metric, years):
    # Accept an unnumbered heading, alternative title or arbitrary chapter order.
    header = _unique(
        r"(?:对" + subject + "的影响|" + subject + r"(?:调整情况|调整明细|调整影响))"
        r"[:：]?(?:单位[:：]?(?:人民币)?元(?:币种[:：]人民币)?)?"
        r"(?:项目|指标|科目)((?:20\d{2}年度){2,10})(?=" + first_metric + ")",
        text,
    )
    if not header:
        return None
    cols = _year_list(header[1])
    if len(cols) != len(years) or set(cols) != set(years):
        return None
    # Delimit rows by the next genuine table / section heading. Free prose cannot fill missing cells.
    end = re.search(
        r"(?:[（(][一二三四五六七八九十0-9]+[）)]|[一二三四五六七八九十]+[、.]|"
        r"(?:(?:对)?(?:合并资产负债表|合并现金流量表|母公司利润表|合并利润表|主要财务指标)"
        r"(?:的影响|调整情况|调整明细|调整影响)))",
        text[header.end() :],
    )
    block = text[header.end() : header.end() + end.start()] if end else text[header.end() :]
    return cols, block


def _has(text, patterns):
    return all(re.search(pattern, text) for pattern in patterns)


def issuer_statement(text, title):
    """Require operative scope, signed issuer, matched separate statements and unchanged metrics."""
    if not re.search(r"(?:关于)?前期会计差错更正(?:情况)?的公告$", title) or re.search(
        UNCERTAIN, text
    ):
        return None
    text = _wording(text)
    cover = _unique(
        r"(?:证券|公司)代码[:：](\d{6})(?:证券|公司)简称[:：]([^:：]{1,14}?)"
        r"公告编号[:：][\d—–-]+([\u4e00-\u9fffA-Za-z0-9]{2,45}股份有限公司)"
        r"(?:关于)?前期会计差错更正(?:情况)?的公告",
        text,
    )
    scope = _unique(
        r"(?:采用|按照|以)追溯重述法(?:对|调整)(" + YEARS + r")财务报表"
        r"(?:相关项目|相关科目)?(?:进行调整|予以重述|进行重述)?[。；]",
        text,
    )
    overview = _unique(
        r"(?:本次|此次)(?:会计)?差错更正(?:对|涉及)(?:公司)?("
        + YEARS
        + r")(?:的)?合并财务报表(?:相关项目|相关科目)?(?:的影响如下|调整情况如下|调整如下)",
        text,
    )
    if not cover or not scope or not overview:
        return None
    years = _year_list(scope[1])
    if len(set(years)) != len(years) or _year_list(overview[1]) != years:
        return None
    unchanged = r"(?:不影响(?:公司)?各期净利润、净资产(?:及|和|以及)现金流量|各期净利润、净资产(?:及|和)现金流量均无影响)"
    classification = (
        r"仅(?:对)?(?:研发费用、营业成本|营业成本、研发费用)(?:等)?"
        r"(?:报表项目)?(?:的)?(?:列报分类产生影响|之间的列报调整|之间的重分类)"
    )
    if not _has(
        text,
        (
            unchanged,
            classification,
            r"(?:营业成本调减、研发费用调增|调减营业成本、调增研发费用)[，,](?:两者|两项)(?:金额相等|金额相同|等额)"
            r"[，,]对营业利润、利润总额(?:、|及)净利润均无影响",
            r"(?:不影响资产、负债(?:及|和)所有者权益各项目|资产、负债(?:及|和)所有者权益各项目均无影响)",
            r"(?:不影响现金流量表各项目|现金流量表各项目均无影响)",
        ),
    ):
        return None
    signed = re.search(re.escape(cover[3]) + r"董事会(20\d{2})年(\d{1,2})月(\d{1,2})日[。]?$", text)
    if (
        not signed
        or max(years) >= signed[1]
        or set(re.findall(r"(20\d{2})年度", text)) != set(years)
    ):
        return None
    try:
        signed_on = date(*map(int, signed.groups())).isoformat()
    except ValueError:
        return None
    if re.search(CURRENT_CHANGE, text):
        return None
    group = _effect_table(text, "合并利润表", "营业收入", years)
    parent = _effect_table(text, "母公司利润表", "营业收入", years)
    ratios = _effect_table(text, "主要财务指标", "基本每股收益", years)
    if not group or not parent or not ratios:
        return None
    total = r"(?:不影响|无影响){" + str(len(years)) + "}"

    def rows_unchanged(block, names):
        return all(_unique(r"(?<!的)" + name + total, block) for name in names)

    changes = {}
    for cols, block in (group, parent):
        costs = _deltas(block, "营业成本", "-", len(cols))
        expenses = _deltas(block, "研发费用", "+", len(cols))
        if (
            not costs
            or costs != expenses
            or any(cost <= 0 for cost in costs)
            or not rows_unchanged(block, ("营业收入", "净利润"))
        ):
            return None
        known_changes = re.sub(
            r"(?:营业成本|研发费用)(?:[+\-]" + MONEY + r"){" + str(len(cols)) + "}", "", block
        )
        if re.search(r"[+\-]\d", known_changes):
            return None
        values = dict(zip(cols, costs, strict=True))
        if changes and changes != values:
            return None
        changes = values
    if (
        not rows_unchanged(group[1], ("营业利润", "利润总额", "少数股东损益"))
        or not re.search(
            "归属于母公司所有者的(?:净利润" + total + "|净" + total + "利润)", group[1]
        )
        or not rows_unchanged(ratios[1], ("基本每股收益", "稀释每股收益", "加权平均净资产收益率"))
    ):
        return None
    rate_row = r"((?:[+]" + MONEY + r"个百分点){" + str(len(years)) + r"})(?![+\d])"
    margin = _unique("毛利率" + rate_row, ratios[1])
    research = _unique("研发费用率" + rate_row, ratios[1])
    if not margin or not research or margin[1] != research[1]:
        return None
    issuer, short = cover[3], cover[2]
    citation = _unique(
        r"(?:会计师事务所意见|审计机构意见|鉴证意见)[:：]?"
        r"([\u4e00-\u9fff]{2,16}会计师事务所(?:（特殊普通合伙）)?)"
        r"(?:出具了|出具)《" + re.escape(issuer + AUDIT_TITLE) + r"》[，,]",
        text,
    )
    if not citation:
        return None
    titles = list(dict.fromkeys(re.findall(r"《([^《》]{2,120})》", text)))
    standards = (
        r"企业会计准则(?:解释)?第\d+号(?:[—–-]+(?:无形资产|会计政策、会计估计变更和差错更正|存货|收入))?",
        r"公开发行证券的公司信息披露编报规则第\d+号[—–-]+财务信息的更正及相关披露(?:（20\d{2}年修订）)?",
    )
    others = [
        t
        for t in titles
        if not any(re.fullmatch(pattern, t) for pattern in standards)
        and t not in ("无形资产准则实施问答", issuer + AUDIT_TITLE, STATEMENT_TITLE)
    ]
    return {
        "issuer": issuer,
        "short_name": short,
        "issuer_code": cover[1],
        "years": sorted(years),
        "deltas_yuan": {y: format(x, "f") for y, x in changes.items()},
        "statement": scope[0],
        "signed_on": signed_on,
        "reported_rate_changes_pp": dict(zip(ratios[0], re.findall(MONEY, margin[1]), strict=True)),
        "audit_firm": citation[1],
        "audit_title": AUDIT_TITLE,
        "referenced_titles": others,
    }


def _audit_tables(pages, expected, unread_tail):
    """Match the actual before/change/after cells, including tables crossing a page break."""
    header = "项目调整前金额调整金额调整后金额"
    periods = expected["deltas_yuan"]
    tables = {}
    scope = year = None
    headers = set()
    for page in pages:
        for line in page.splitlines():
            compact = _wording("".join(line.split()))
            heading = re.fullmatch(
                r"(?:[（(][一二三四五六七八九十0-9]+[）)]|[一二三四五六七八九十0-9]+[、.])?"
                r"(?:对)?(合并|母公司)利润表(?:的影响|调整情况|调整明细|调整影响)[:：]?",
                compact,
            )
            if heading:
                scope, year = heading[1], None
                if scope in tables:
                    return None
                tables[scope] = {}
                continue
            if scope is None:
                continue
            period = re.fullmatch(r"(?:[0-9]+[、.]|[（(][0-9]+[）)])?(20\d{2})年度", compact)
            if period:
                year = period[1]
                if year not in periods or year in tables[scope]:
                    return None
                tables[scope][year] = {}
                continue
            if compact == header:
                if not year:
                    return None
                headers.add((scope, year))
                continue
            values = line.replace("−", "-").strip().split()
            if len(values) < 2 or not re.fullmatch(r"[+\-]?" + MONEY, values[-1]):
                continue
            if not year or (scope, year) not in headers:
                return None
            first_value = next(
                (i for i, v in enumerate(values) if re.fullmatch(r"[+\-]?" + MONEY, v)), 0
            )
            if first_value < 1:
                return None
            field = _wording("".join(values[:first_value]))
            cells = values[first_value:]
            if not all(re.fullmatch(r"[+\-]?" + MONEY, v) for v in cells):
                return None
            values = [_scalar(v) for v in cells]
            seen = tables[scope][year]
            if field in seen:
                return None
            seen[field] = len(cells)
            if field in {"研发费用", "营业成本"}:
                change = Decimal(periods[year]) * (-1 if field == "营业成本" else 1)
                if len(values) != 3 or values[1] != change or values[0] + change != values[2]:
                    return None
            elif (
                len(values) not in (2, 3)
                or values[0] != values[-1]
                or (len(values) == 3 and values[1] != 0)
            ):
                return None
    if set(tables) != {"合并", "母公司"} or any(
        set(table) != set(periods) for table in tables.values()
    ):
        return None
    for scope, table in tables.items():
        for year, rows in table.items():
            required = {"营业收入", "营业成本", "研发费用", "净利润"}
            if scope == "合并":
                required.update({"归属于母公司所有者的净利润", "少数股东损益"})
            # The signed opinion and issuer's consolidated data decide current impact.
            # Only the optional parent-only result on an unreadable final continuation may be out of scope.
            if unread_tail and scope == "母公司" and year == next(reversed(table)):
                required.discard("净利润")
            if not required <= rows.keys():
                return None
    return {
        scope: {year: sorted(rows) for year, rows in table.items()}
        for scope, table in tables.items()
    }


def attestation_evidence(pages, expected):
    """Use the declared physical extent of the complete signed opinion and its numbered appendix."""
    from china_stock_sim.market.disclosure_text import MAX_PAGES, MAX_TEXT

    parts = [_wording("".join(s.split())) for s in pages]
    if (
        not 2 < len(parts) < MAX_PAGES
        or any(len(p) >= MAX_TEXT for p in pages)
        or [getattr(p, "number", i) for i, p in enumerate(pages, 1)]
        != list(range(1, len(parts) + 1))
    ):
        return None
    toc = re.fullmatch(
        r"目录(?:[一1][、.])?" + AUDIT_TITLE + r"[.…]+第1(?:[—–-](\d+))?页"
        r"(?:[二2][、.])?" + STATEMENT_TITLE + r"[.…]+第(\d+)(?:[—–-](\d+))?页",
        parts[0],
    )
    if not toc:
        return None
    opinion_end = int(toc[1] or 1)
    appendix_start = int(toc[2])
    if (
        appendix_start != opinion_end + 1
        or int(toc[3] or appendix_start) != len(parts) - 1
        or appendix_start >= len(parts)
    ):
        return None
    if not all(parts[: appendix_start + 1]) or not all(parts[:-1]):
        return None
    issuer, years = expected["issuer"], expected["years"]
    opinion = "".join(parts[1:appendix_start])
    short = re.escape(expected["short_name"])
    periods = r"[、，]".join(y + "年度" for y in years)
    if (
        not opinion.startswith(AUDIT_TITLE)
        or issuer + "全体股东：" not in opinion
        or expected["audit_firm"] not in parts[opinion_end]
        or "中国注册会计师：" not in parts[opinion_end]
        or not re.search(r"鉴证(?:结论|意见)[:：]?(?:我们|本所)认为", opinion)
        or not re.search(
            r"(?:如实|真实地?)反映了对"
            + short
            + r"公司"
            + periods
            + r"财务报表的重要差错更正情况。",
            opinion,
        )
        or re.search(UNCERTAIN + "|除.{0,80}外|否定意见|未能取得", opinion)
        or re.search(CURRENT_CHANGE, "".join(parts))
        or re.search(UNCERTAIN, "".join(parts[appendix_start:]))
        or not parts[appendix_start].startswith(issuer + STATEMENT_TITLE)
    ):
        return None
    appendix = parts[appendix_start]
    amount = _unique(
        r"(?:公司)?(?:采用|按照)追溯重述法将"
        + periods
        + r"[^。]{1,100}(?:调整至|转入)研发费用[，,](?:相应|等额)调减营业成本[，,]"
        r"(?:调整金额|金额)分别为((?:" + MONEY + r"元[、，]?)+)。",
        appendix,
    )
    if not amount or not re.search(periods + r"的合并(?:及|和)母公司财务报表", appendix):
        return None
    matched = [_scalar(value) for value in re.findall(MONEY, amount[1])]
    if matched != [Decimal(expected["deltas_yuan"][y]) for y in years] or not re.search(
        r"(?:该|本次)更正(?:情况)?属于损益类科目之间的(?:列报调整|重分类)，"
        r"对营业收入、净利润及资产、负债、所有者权益均无影响。",
        appendix,
    ):
        return None
    financial_rows = _audit_tables(pages[appendix_start:], expected, unread_tail=not parts[-1])
    if not financial_rows:
        return None
    return {
        "verified_financial_rows": financial_rows,
        "unread_text_pages": [len(parts)] if not parts[-1] else [],
    }


def verify_attestation(pages, expected):
    return attestation_evidence(pages, expected) is not None


def attestation_route(store, row, fact, cutoff):
    """Match one non-core, explicitly named attachment inside the verified full directory."""
    from china_stock_sim.market.contracts import aware_time
    from china_stock_sim.market.disclosure_catalog import saved_page

    code, day = row["code"], row["date"]
    proof = store.current_coverage(code[:2], day, day, cutoff)
    if not proof or proof["provider"] != row["source"] or not row.get("issuer_id"):
        raise ValueError("鉴证文件的同源完整目录尚未核实")
    store.repo.by_ids([proof["id"]])
    original = store.repo.read_validated_raw(proof["raw_ref"])
    count = proof["payload"]["page_count"]
    titles = {
        fact["audit_title"],
        fact["issuer"] + fact["audit_title"],
        fact["short_name"] + "：" + fact["audit_title"],
        fact["short_name"] + ":" + fact["audit_title"],
    }
    hits = []
    issuer_listed = False
    for number, ref in enumerate(original["dependencies"][:count], 1):
        page = saved_page(
            store.repo.read_validated_raw(ref), row["source"], code[:2], day, day, number
        )
        for candidate in page["rows"]:
            if (
                candidate["code"] != code
                or candidate["issuer_id"] != row["issuer_id"]
                or candidate["date"] != day
            ):
                continue
            if (
                candidate["document_id"] == row["document_id"]
                and candidate["title"] == row["title"]
            ):
                issuer_listed = True
            if (
                candidate["title"] in titles
                and candidate["document_id"] != row["document_id"]
                and aware_time(candidate["published_at"]) <= aware_time(cutoff)
            ):
                hits.append((candidate, ref))
    if not issuer_listed or len(hits) != 1 or not hits[0][0].get("attachment_path"):
        raise ValueError("鉴证文件需要唯一的同发行人同日目录原件")
    candidate, ref = hits[0]
    return {
        "code": code,
        "date": day,
        "provider": row["source"],
        "issuer_id": row["issuer_id"],
        "document_id": candidate["document_id"],
        "title": candidate["title"],
        "path": candidate["attachment_path"],
        "published_at": candidate["published_at"],
        "source_page_ref": ref,
        "coverage_ref": proof["raw_ref"],
        "coverage_available_at": proof["available_at"],
    }


def _historical_dates(text, year):
    periods = re.findall(r"(20\d{2})年(?:度|半年|第?.季度|前三季|[上下]半年|12月31日|[1-9]月末|财务报表|净利润)", text)
    return all(period < year for period in periods)


def allocation_statement(text, periods):
    """Bind a signed retrospective allocation to the named assurance report."""
    cover = re.match(r"证券代码[:：](\d{6})证券简称[:：](.{1,14}?)(?:公告)?编号[:：]\d{4}-\d{1,6}"
                     r"([\u4e00-\u9fffA-Za-z0-9]{2,45}股份有限公司)关于前期会计差错更正的公告", text)
    audit = _unique(r"会计师事务所的鉴证结论(.{2,32}?会计师事务所（特殊普通合伙）)"
                    r"对《(.{2,55}?)前期会计差错更正专项说明》出具了相关鉴证报告"
                    r"【([^】]{2,45}专字（20\d{2}）第[A-Za-z0-9]+号)】", text)
    if not cover or not audit or cover[3] != audit[2]:
        return None
    signed = re.search(re.escape(cover[3]) + r"董事会(20\d{2})年(\d{1,2})月(\d{1,2})日$", text)
    # Describing the prior error is distinct from uncertainty about the new correction.
    review = re.sub(r"未能(?=合理运用|公允反映|恰当反映)", "", text)
    if (not signed or re.search(UNCERTAIN, review)
            or re.search(r"本期|本年度|本季度|当期|本报告期|今年|本年利润|上调|下调", text)
            or not _historical_dates(text, signed[1])):
        return None
    year = periods["adjustment_year"]
    if (periods["adjustment_tables"] != [year] or len(periods["explicit_no_impact"]) != 1
            or not year < periods["explicit_no_impact"][0] < signed[1]
            or not all(token in text for token in (
                "采用追溯重述法", year+"年度合并报表调整如下", year+"年度母公司报表调整如下",
                "对财务报表对应项目进行追溯调整", "审议通过了《关于前期会计差错更正的议案》"))
            or "（" + signed[1] + "）" not in audit[3]):
        return None
    try:
        day = date(*map(int, signed.groups())).isoformat()
    except ValueError:
        return None
    return {"code": cover[1], "issuer": cover[3], "short_name": cover[2], "auditor": audit[1],
            "report_number": audit[3], "signed": day, "periods": periods}


def _affirmative_review(whole, last, issuer, year):
    """Require a dated authorization and a single, uncontradicted conclusion."""
    approval = _unique(r"本专项说明业经" + re.escape(issuer) +
                       r"董事会于(20\d{2})年(\d{1,2})月(\d{1,2})日批准对外报出(?=[。.]|$)", whole)
    if (not approval or approval[1] != year or "批准对外报出" not in last
            or whole.count("批准对外报出") != 1):
        return False
    try:
        date(*map(int, approval.groups()))
    except ValueError:
        return False
    opinion = _unique(r"鉴证结论[：:]?经(?:核查|核验|核实)，我们(?:没有发现|未发现)"
                      r"(?P<subject>[^。；！？.]{1,140})在所有重大方面存在不一致[。.]", whole)
    if (not opinion or whole.count("鉴证结论") != 1 or "专项说明" not in opinion["subject"]
            or re.search("但|然而|并非|不能|无法|不一致|发现|除外|保留|未能", opinion["subject"])):
        return False
    # The scope paragraph may describe what was checked, including the words
    # “存在不一致形成结论”. Do not mistake that description for an adverse finding.
    scope = r"以对我们是否发现任何事项使我们相信专项说明[^。；]{1,130}在所有重大方面存在不一致形成结论。"
    rest = re.sub(scope, "", whole[:opinion.start()]) + whole[opinion.end():]
    return not re.search(
        r"无法表示|不予批准|未经批准|撤销批准|未获批准|未通过|不再适用|撤回.{0,12}结论|"
        r"补充(?:核查|核实|核验|鉴证|结论)|更正(?:上述|原)结论|"
        r"(?:发现|确认|表明|认为)[^。；]{0,140}(?:不一致|重大错报|重大差异|不符合)|"
        r"存在(?:重大)?不一致|存在重大(?:错报|差异)", rest)


def scan_identifiers(pages):
    """Cross-check the report identity and table headings. Never extract trading amounts."""
    # Normalize typography only. A 16-page scan can be truncated by Vision.
    punctuation = str.maketrans("(),", "（），")
    text = ["".join(p.split()).translate(punctuation) for p in pages]
    if (not 4 <= len(text) < 16 or any(len(p) >= 16000 for p in pages)
            or not text[0] or not all(text[2:])):
        return None
    whole = "".join(text)
    heading = _unique(r"关于([\u4e00-\u9fffA-Za-z0-9]{2,45}股份有限公司)前期会计差错更正的专项鉴证报告"
                      r"([^号]{2,32}专字（20\d{2}）第[A-Za-z0-9]+号)", whole)
    if not heading or heading[1]+"前期会计差错更正专项说明" not in whole:
        return None
    scope = _unique(r"并对((?:20\d{2}年度[、，及和])+20\d{2}年度)的合并财务报表相关数据进行追溯调整", whole)
    if (not scope or not _historical_dates(whole, re.search(r"（(20\d{2})）第", heading[2])[1])
            or not _affirmative_review(whole, text[-1], heading[1], re.search(r"（(20\d{2})）第", heading[2])[1])
            or re.search(r"业绩预告|业绩快报|本年度|本季度|本期净利润|本报告期|业绩上调|业绩下调|(?<!无)保留意见|无法发表|否定意见", whole)):
        return None
    years = sorted(set(_year_list(scope[1])))
    if years != sorted(set(re.findall(r"(20\d{2})年度合并报表调整如下", whole))):
        return None
    return {"issuer": heading[1], "report_number": heading[2], "table_years": years}


def same_feed_groups(rows, daily, issuer):
    """Partition by signed report number, with no reused original or ambiguous role."""
    if not rows or len(rows) % 2:
        return None
    groups = {}
    for row in rows:
        doc = row.get("document") or {}
        fact = (doc.get("financial_context") or {}).get("allocation_statement")
        support = doc.get("scan_identifiers")
        if bool(fact) == bool(support):
            return None
        number = (fact or support).get("report_number")
        if not number:
            return None
        groups.setdefault(number, []).append(row)
    if any(len({row[field] for row in rows}) != len(rows)
           for field in ("document_id", "observation_id")):
        return None
    result, used = [], set()
    for group in groups.values():
        pair = historical_allocation(group, daily, issuer=issuer)
        if not pair or used.intersection(pair):
            return None
        used.update(pair)
        result.append(pair)
    return result


def allocation_groups(group, directory):
    """Accept only a unique complete partition of independently attested pairs."""
    from itertools import combinations

    if len(group) == 4:
        pair = historical_allocation(group, directory)
        return [pair] if pair else None
    if len(group) not in (8, 12, 16):
        return None
    buckets = {}
    for row in group:
        doc = row.get("document") or {}
        blob = doc.get("pdf", {}).get("_evidence_ref", {}).get("sha256")
        buckets.setdefault((row.get("possible_same_announcement"), blob), []).append(row)
    if any(len(rows) != 2 for rows in buckets.values()):
        return None
    result = {}
    groups = []
    used = set()
    for left, right in combinations(buckets.values(), 2):
        pair = historical_allocation(left + right, directory)
        if not pair:
            continue
        ids = {r["observation_id"] for r in left + right}
        if len(ids) != 4 or used & ids or result.keys() & pair.keys():
            return None
        used.update(ids)
        result.update(pair)
        groups.append(pair)
    return groups if len(used) == len(group) else None


def historical_allocation(group, directory, *, issuer=None):
    """Only the historical scope is common. Never reconcile the differing amounts."""
    from china_stock_sim.market.disclosure_catalog import catalog_title

    # When both complete views select the same feed, withdrawn aliases must
    # stay excluded. Require both actual originals in both membership lists.
    single = issuer is not None
    if single and (issuer["provider"] != directory["provider"]
                   or issuer["provider"] not in {"cninfo", "sse"}
                   or any(not v["payload"].get("complete") or "source_rows" not in v["payload"]
                          for v in (issuer, directory))
                   or len({r["observation_id"] for r in group}) != 2
                   or len({r["document_id"] for r in group}) != 2):
        return None
    if len(group) != (2 if single else 4) or any(row.get("explicit_related") for row in group):
        return None
    buckets = {}
    for row in group:
        key = row.get("possible_same_announcement")
        doc = row.get("document") or {}
        if single:
            key = row["observation_id"]
            if (row.get("possible_same_announcement") or row["source"] != issuer["provider"]
                    or issuer["code"] != row["code"] or directory["code"] != row["code"][:2]
                    or any(v["payload"]["member_ids"].count(key) != 1 for v in (issuer, directory))):
                return None
        if (not key or row.get("category") != "CORRECTION"
                or doc.get("extractor_version") not in (7, 8) or doc.get("fields") != {}
                or doc.get("period_end") is not None or doc.get("code") != row["code"]
                or doc.get("document_id") != row["document_id"] or doc.get("date") != row["date"]
                or doc.get("catalog_observation_id") != row["observation_id"]):
            return None
        buckets.setdefault(key, []).append(row)
    if len(buckets) != 2:
        return None
    pairs = {}
    for rows in buckets.values():
        if single:
            primary, = rows
            blob = primary["document"].get("pdf", {}).get("_evidence_ref", {}).get("sha256")
            if not re.fullmatch("[a-f0-9]{64}", blob or ""):
                return None
            pairs[blob] = (primary, None)
            continue
        if len(rows) != 2 or len({r["source"] for r in rows}) != 2:
            return None
        listed = [r for r in rows if r["observation_id"] in directory["payload"]["member_ids"]]
        if len(listed) != 1 or listed[0]["source"] != directory["provider"]:
            return None
        primary = listed[0]
        peer = next(r for r in rows if r is not primary)
        doc = primary["document"]
        blob = doc.get("pdf", {}).get("_evidence_ref", {}).get("sha256")
        if (not re.fullmatch("[a-f0-9]{64}", blob or "") or catalog_title(primary["title"]) != catalog_title(peer["title"])
                or any(doc.get(k) != peer["document"].get(k) for k in
                       ("pdf", "financial_context", "scan_identifiers", "scan_rule", "source_excerpt", "parse_state"))):
            return None
        pairs[blob] = (primary, peer)
    if len(pairs) != 2:
        return None
    originals = [r for r, _ in pairs.values()
                 if (r["document"].get("financial_context") or {}).get("allocation_statement")]
    if len(originals) != 1:
        return None
    notice = originals[0]
    report = next(r for r, _ in pairs.values() if r is not notice)
    fact = notice["document"]["financial_context"]["allocation_statement"]
    support = report["document"].get("scan_identifiers") or {}
    scope = fact["periods"]
    if (notice["document"].get("parse_state") != "TEXT_ONLY"
            or report["document"].get("parse_state") != "NO_TEXT"
            or report["document"].get("scan_rule") != SCAN_RULE
            or notice["code"] != report["code"] or notice["date"] != report["date"]
            or fact["code"] != notice["code"][2:] or fact["signed"] != notice["date"]
            or catalog_title(notice["title"]) != catalog_title(fact["short_name"] + "关于前期会计差错更正的公告")
            or catalog_title(report["title"]) != catalog_title(
                fact["auditor"] + "关于" + fact["short_name"] + "前期会计差错更正专项鉴证报告")
            or support.get("issuer") != fact["issuer"] or support.get("report_number") != fact["report_number"]
            or support.get("table_years") != [scope["adjustment_year"], *scope["explicit_no_impact"]]
            or any(y >= notice["date"][:4] for y in support["table_years"])):
        return None
    return pairs
