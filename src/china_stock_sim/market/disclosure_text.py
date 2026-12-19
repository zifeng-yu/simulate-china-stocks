"""Local, bounded PDF text extraction and conservative financial field recognition."""

import io
import json
import re
import subprocess
import sys
from datetime import date
from decimal import Decimal

from china_stock_sim.market.providers.disclosures import PDF_BYTES

MAX_PAGES = 16
MAX_TEXT = 16_000
MAX_STATEMENT_PAGE = 512
STATEMENT_PAGES = 3
EXTRACTOR_VERSION = 8
METRICS = {
    "net_profit": r"归属于(?:上市公司|本公司|母公司)(?:的)?(?:(?:股东|所有者)(?:的)?)?净利润",
    "recurring_profit": r"(?:归属于(?:上市公司|本公司|母公司)(?:的)?(?:股东|所有者)(?:的)?)?"
                        r"扣除非经常性损益(?:后的?|的)?净利润",
    "revenue": r"营业(?:总收入|收入)",
    "operating_cash": r"经营活动产生的现金流量净额",
}
NUMBER = r"[-−+]?\d[\d,]*(?:\.\d+)?"
AMOUNT = re.compile(
    rf"(?P<lo>{NUMBER})(?P<lu>亿元|万元|元)?(?:[~～—－至](?P<hi>{NUMBER}))?"
    r"(?P<unit>亿元|万元|元)"
)
UNITS = {"元": Decimal(1), "万元": Decimal(10000), "亿元": Decimal(100000000)}
TABLE_NUMBER = re.compile(rf"(?<![\d.]){NUMBER}%?|[—–]+")
METRIC_PATTERN = re.compile("|".join(f"(?P<{key}>{METRICS[key]})"
                                    for key in ("recurring_profit", "net_profit", "revenue",
                                                "operating_cash")))
SCOPE_PATTERN = re.compile(r"(合并|母公司)(?:口径|利润表|财务报表|现金流量表)")
PERIOD_LABEL = r"(?:业绩预告期间|业绩快报期间|财务报告期间|报告期间|报告期)"


class _SourcePage(str):
    def __new__(cls, text, number):
        value = super().__new__(cls, text)
        value.number = number
        return value


def scan_pages(raw, timeout):
    """Offline Vision only. The source is constant, the untrusted PDF is stdin."""
    if sys.platform != "darwin" or len(raw) > PDF_BYTES or not raw.startswith(b"%PDF-"):
        raise ValueError("OCR_UNAVAILABLE")
    try:
        proc = subprocess.run(["/usr/bin/swift", "-e", _VISION], input=raw,
                              capture_output=True, timeout=timeout, check=False)
        if proc.returncode:
            raise ValueError("OCR_UNAVAILABLE")
        rows = json.loads(proc.stdout)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        raise ValueError("OCR_UNAVAILABLE") from exc
    if (not isinstance(rows, list) or not 1 <= len(rows) <= MAX_PAGES
            or any(not isinstance(v, str) or len(v) > MAX_TEXT for v in rows)
            or not any(v.strip() for v in rows)):
        raise ValueError("OCR_EMPTY")
    return [_SourcePage(text, i) for i, text in enumerate(rows, 1)]


def pdf_pages(raw, timeout):
    """Return bounded text only; bytes and pages never become executable instructions."""
    try:
        run = subprocess.run([sys.executable, "-m", __name__], input=raw,
                             capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("公告 PDF 解析超时") from exc
    if run.returncode:
        raise ValueError("公告 PDF 解析失败或缺少 disclosure 可选依赖")
    result = json.loads(run.stdout)
    if (not isinstance(result, list) or len(result) > MAX_PAGES + STATEMENT_PAGES
            or not all(isinstance(x, list) and len(x) == 2 and type(x[0]) is int and 1 <= x[0] <= MAX_STATEMENT_PAGE
                       and isinstance(x[1], str) and len(x[1]) <= MAX_TEXT for x in result)
            or [x[0] for x in result] != sorted(set(x[0] for x in result))):
        raise ValueError("公告 PDF 解析结果越界")
    tail = [number for number, _ in result if number > 40]
    if len(tail) > STATEMENT_PAGES or tail and tail != list(range(tail[0], tail[0] + len(tail))):
        raise ValueError("财务报告定向补页不连续或超限")
    return [_SourcePage(text, number) for number, text in result]


def _yuan(text, unit):
    return format(Decimal(text.replace(",", "").replace("−", "-")) * UNITS[unit], "f")


def _forecast(segment):
    # A compact clause must have a money unit. Percentages and ambiguous approximations
    # are not interchangeable with exact ranges.
    match = AMOUNT.search(segment)
    if match is None:
        return None
    low = _yuan(match["lo"], match["lu"] or match["unit"])
    high = _yuan(match["hi"], match["unit"]) if match["hi"] else low
    if Decimal(low) > Decimal(high):
        return None
    cue = re.search(r"(亏损|盈利)[:：]?$", segment[:match.start()])
    if cue and cue[1] == "亏损" and Decimal(low) >= 0:
        low, high = format(-Decimal(high), "f"), format(-Decimal(low), "f")
    elif cue and ((cue[1] == "盈利" and Decimal(low) < 0)
                  or (cue[1] == "亏损" and Decimal(high) > 0)):
        return None
    return {"lower": low, "upper": high, "unit": "CNY",
            "precision": "APPROXIMATE" if re.search("约|左右", segment[:match.end()+4])
            else ("RANGE" if match["hi"] else "POINT")}


def _table(segment, header, unit, basis, *, percent_headers=False):
    # A physical column boundary is mandatory. A greedy numeric search silently
    # splits adjacent PDF glyphs ("341.40584,457") into plausible wrong amounts.
    row = segment.strip().splitlines()
    if not row:
        return None
    tail = []
    for cell in row[0].split():
        if cell in {"不适用", "—", "–", "-"}:
            tail.append("—")
        elif re.fullmatch(r"[-−+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?%?", cell):
            tail.append(cell.replace(",", ""))
        else:
            break
    quarterly = bool(re.search("年初至报告期末|年初至本报告期末", header))
    if not quarterly:
        if (basis != "UNCONFIRMED"
                and re.search("本报告期|本年|本年度|本期", header)
                and re.search("上年同期|上年|上年度", header) and len(tail) in {2, 3, 4}
                and all(re.fullmatch(NUMBER, v) for v in tail[:2])):
            number = _yuan(tail[0], unit)
            result = {"lower": number, "upper": number, "unit": "CNY",
                      "precision": "POINT", "basis": basis}
            if not re.search("调整前|调整后", header):
                result["previous_year"] = _yuan(tail[1], unit)
            return result
        return None
    if len(tail) != 4:
        return None
    percent = r"[-−+]?\d+(?:\.\d+)?"
    if not (re.fullmatch(NUMBER, tail[2])
            and re.fullmatch(percent + ("%?" if percent_headers else "%"), tail[3])):
        return None
    if not (tail[1].endswith("%") or "—" in tail[1] or "–" in tail[1]
            or (percent_headers and re.fullmatch(percent, tail[1]))):
        return None
    amount = _yuan(tail[2], unit)
    growth = Decimal(tail[3].removesuffix("%").replace("−", "-"))
    # Published growth is retained. Never infer a historical original from a rounded rate.
    result = {"lower": amount, "upper": amount, "unit": "CNY", "precision": "POINT",
              "basis": "YEAR_TO_DATE", "growth_percent": str(growth)}
    if re.fullmatch(NUMBER, tail[0]):
        result["single_quarter"] = _yuan(tail[0], unit)
    return result


def _layout_fields(page, header, basis, category, following):
    """Join wrapped labels in the left column while preserving numeric column order."""
    fields, recognized = {}, set()
    lines = page.splitlines()
    # A page footer can interrupt a wrapped label. Bind only an exact continuation,
    # keeping the numerical evidence on the page that actually prints it.
    continuation = next((s.strip() for s in following.splitlines()[:8]
                         if re.fullmatch(r"\s*(?:金流量净额|流量净额|量净额|净额)(?:[（(]元[）)])?\s*", s)), "")
    for i, line in enumerate(lines):
        if not line.strip() or not re.match(r"\s*(?:归属于|扣除|营业|经营活动)", line):
            continue
        label, values, evidence = "", [], []
        parts = lines[i:i+3]
        if continuation and i >= len(lines)-5:
            without_footer = [s for s in parts if s.strip() and not re.fullmatch(r"\s*\d+\s*/\s*\d+\s*", s)]
            if 1 <= len(without_footer) < len(parts):
                parts = without_footer + [continuation]
        for part in parts:
            columns = re.split(r"\s{3,}", part.strip(), maxsplit=1)
            label += "".join(columns[0].split())
            if len(columns) == 2:
                values.append(columns[1])
            evidence.append(part.strip())
            match = METRIC_PATTERN.match(label)
            if not match:
                continue
            key = match.lastgroup
            if key in recognized:
                break
            if not values:
                break
            if category in {"FORECAST", "CORRECTION"}:
                if not ("本报告期" in header and "上年同期" in header):
                    break
                cells = ["".join(cell.split()) for source in values
                         for cell in re.split(r"\s{3,}", source)]
                value = _forecast(cells[0])
                if value:
                    value["basis"] = basis
                    if len(cells) == 2 and re.match(r"^(?:盈利|亏损|[-−+]?\d)", cells[1]):
                        previous = _forecast(cells[1])
                        if previous and previous["precision"] == "POINT":
                            value["previous_year"] = previous["lower"]
            else:
                unit_pattern = r"^[（(](亿元|万元|元)[）)]"
                unit = re.match(unit_pattern, label[match.end():]) or re.search(
                    r"单位[:：]?(亿元|万元|元)", header)
                before = "".join("".join(line.split()) for line in lines[max(0, i-12):i])
                percent_headers = len(re.findall(r"[（(]%[）)]", before)) >= 2
                value = _table(values[0], header, unit[1], basis,
                               percent_headers=percent_headers) if unit else None
            recognized.add(key)
            if value:
                fields[key] = {**value, "excerpt": " ".join(evidence)[:330]}
            break
    return fields, recognized


def quarter_report_period(title):
    """Match only the complete first/third-quarter report title, without a qualifier."""
    hit = re.fullmatch(r"(20\d{2})年第?([一三])季度报告", "".join(title.split()))
    return hit[1] + ("-03-31" if hit[2] == "一" else "-09-30") if hit else None


def _quarter_cover(pages, title, context):
    period = quarter_report_period(title)
    if (not period or not pages or getattr(pages[0], "number", 1) != 1
            or context.get("period_end") != period or not context.get("issuer_security_code")):
        return None
    cover = pages[0]
    # Accept a standalone physical cover heading. Summaries, translations and
    # multiple report headings cannot establish the title of a full original.
    lines = ["".join(line.split()) for line in cover.splitlines()]
    joined = "".join(lines)
    codes = set(re.findall(r"(?:证券|公司)代码[:：](\d{6})(?!\d)", joined))
    if codes != {context["issuer_security_code"]}:
        return None
    names = {line for line in lines if quarter_report_period(line)}
    if (len(names) != 1 or re.search(r"报告摘要|英文(?:版|本)|译本|翻译|修订|更正|草案|附件|母公司", joined)
            or len(cover) >= MAX_TEXT):
        return None
    heading = names.pop()
    periods = {quarter_report_period(label) for label in
               re.findall(r"20\d{2}年第?[一三]季度报告", joined)}
    if periods == {period} and quarter_report_period(heading) == period:
        return {"title": heading, "page": 1}
    return None


def report_period(title):
    period = re.search(r"(20\d{2})年(?:度)?(?:第)?([一三])季(?:度|报)", title)
    if period:
        return f"{period[1]}-" + ("03-31" if period[2] == "一" else "09-30")
    alternate = re.search(r"(20\d{2})年(前三季度|上半年|半年度|前半年度|半年报|中报)", title)
    if alternate:
        month_day = "09-30" if alternate[2] == "前三季度" else "06-30"
        return f"{alternate[1]}-{month_day}"
    annual = re.search(r"(20\d{2})年(?:年)?(?:度|报)", title)
    if annual:
        return f"{annual[1]}-12-31"
    return None


def _financial_context(combined, title, category):
    dates = set()
    period = report_period(title)
    for raw in re.findall(rf"{PERIOD_LABEL}[:：]?(?:为)?(20\d{{2}}年\d{{1,2}}月\d{{1,2}}日)"
                          r"(?:至|~|—)(20\d{2}年\d{1,2}月\d{1,2}日)", combined):
        try:
            dates.add(tuple(date(*map(int, re.findall(r"\d+", token))).isoformat() for token in raw))
        except ValueError:
            continue
    mentioned = {end for _, end in dates}
    if category == "CORRECTION":
        for left, right in re.findall(r"(20\d{2})(?:年度?)?[至到—-](20\d{2})年度", combined):
            mentioned.update((left + "-12-31", right + "-12-31"))
    if category == "CORRECTION" and period is None:
        mentioned.update(f"{year}-12-31" for year in re.findall(
            r"(20\d{2})年(?:度|12月31日)", combined))
    if period:
        mentioned.add(period)
    review = None
    if len({end for _, end in dates} | ({period} if period else set())) > 1:
        review, period = "CONFLICTING_PERIODS", None
    elif category == "CORRECTION" and len(mentioned) > 1:
        review, period = "MULTIPLE_PERIODS", None
    elif period is None and len(mentioned) == 1:
        period = next(iter(mentioned))
    basis = "UNCONFIRMED"
    if period:
        starts = {start for start, end in dates if end == period}
        if starts == {period[:4] + "-01-01"}:
            basis = "YEAR_TO_DATE"
        elif starts == {period[:4] + "-07-01"} and period.endswith("-09-30"):
            basis = "SINGLE_QUARTER"
        elif not starts and (period.endswith(("-03-31", "-06-30", "-12-31"))
                             or "前三季度" in title):
            basis = "YEAR_TO_DATE"
    scopes = set(SCOPE_PATTERN.findall(combined))
    scope = {"合并": "CONSOLIDATED", "母公司": "PARENT_ONLY"}
    return {"period_end": period, "mentioned_period_ends": sorted(mentioned),
            "basis": basis, "scope": scope[next(iter(scopes))] if len(scopes) == 1
            else "MIXED" if scopes else "UNCONFIRMED",
            "restatement": "MENTIONED" if re.search("追溯调整|前期差错|重述", combined) else "UNSTATED",
            "review_reason": review or ("PERIOD_UNCONFIRMED" if not period else
                                        "BASIS_UNCONFIRMED" if basis == "UNCONFIRMED" else None)}


def _historical_scope(pages):
    """An explicit exclusive scope and present-period disclaimer must both be in the PDF."""
    if not pages or len(pages) >= MAX_PAGES or any(not p.strip() or len(p) >= MAX_TEXT for p in pages):
        return None
    text = "".join("".join(p.split()) for p in pages)
    scope = re.search(r"(?:本次|此次)(?:会计差错更正|更正|追溯调整)(?:仅涉及|仅影响)"
                      r"((?:20\d{2}(?:年度?)?[、至到—-]?)+)年度?", text)
    if not scope or text.count(scope[0]) != 1 or not re.search(r"(?:本次|此次)(?:更正|调整|追溯调整)"
                                  r"(?:不影响(?:本期|本年度)(?:经营业绩|财务报表)|"
                                  r"对(?:本期|本年度)(?:经营业绩|财务报表)(?:无影响|没有影响))[。；]", text):
        return None
    if re.search(r"(?:预计|可能|尚待|尚未|存在不确定|业绩预告|业绩快报|退市风险|同时影响|亦影响|还影响|影响本期净利润|影响本年度净利润)", text):
        return None
    # Referenced notices must resolve to the same issuer's verified originals.
    titles = list(dict.fromkeys(re.findall(r"《([^《》]{2,100})》", text)))
    years = sorted(set(re.findall(r"20\d{2}", scope[1])))
    if any(y > years[-1] for y in re.findall(r"(20\d{2})年度", text)):
        return None
    return {"years": years,
            "statement": scope[0], "referenced_titles": titles}


_GROUP_INCOME = re.compile(r"(?:\d+[、.．])?合并(?:年初到报告期末)?利润表")
_ADJUSTMENT_NO = re.compile(r"公司是否需追溯调整或重述以前年度会计数据[？?：:]?□是[☑☒✅\uf052]否")
_MONEY_CELL = r"[-−]?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}"


def _statement_basis(pages, context, fields):
    """Tie the primary earnings table to named, independently printed consolidated lines."""
    net = fields.get("net_profit", {})
    if (not {"net_profit", "revenue", "recurring_profit"}.issubset(fields)
            or context.get("scope") not in {"UNCONFIRMED", "CONSOLIDATED"}
            or any(v.get("unit") != "CNY" or v.get("basis") != "YEAR_TO_DATE"
                   or v.get("precision") != "POINT" or v.get("page") != net.get("page") for v in fields.values())):
        return None
    periods = [getattr(p, "number", i) for i, p in enumerate(pages, 1)]
    if net.get("page") not in periods:
        return None
    financial_page = "".join(pages[periods.index(net["page"])].split())
    text = "".join("".join(p.split()) for p in pages)
    if (not _ADJUSTMENT_NO.search(financial_page) or len(_ADJUSTMENT_NO.findall(text)) != 1
            or re.search(r"追溯调整|前期差错|重述|调整前|调整后", _ADJUSTMENT_NO.sub("", text))):
        return None
    matches = [(index, n) for index, page in enumerate(pages) for n, line in enumerate(page.splitlines())
               if _GROUP_INCOME.fullmatch("".join(line.split()))]
    if len(matches) != 1:
        return None
    begin, line_number = matches[0]
    table = []
    for index in range(begin, min(len(pages), begin + STATEMENT_PAGES)):
        if periods[index] != periods[begin] + index - begin:
            break
        lines = pages[index].splitlines()[line_number+1:] if index == begin else pages[index].splitlines()
        for line in lines:
            if re.fullmatch(r"(?:\d+[、.．])?(?:母公司|合并)(?:年初到报告期末)?(?:利润表|现金流量表|资产负债表)", "".join(line.split())):
                break
            table.append((periods[index], line.strip()))
        else:
            continue
        break
    if not any(re.fullmatch(r"单位[:：]元", "".join(line.split())) for _, line in table[:8]):
        return None
    period = context.get("period_end") or ""
    if not re.fullmatch(r"20\d{2}-(?:03-31|06-30|09-30|12-31)", period):
        return None
    periods_label = {"03-31": "第一季度", "06-30": "半年度", "09-30": "第三季度", "12-31": "年度"}
    year, name = int(period[:4]), periods_label[period[5:]]
    header_forms = {"项目本期发生额上期发生额", f"项目{year}年{name}{year-1}年{name}"}
    if not any("".join(line.split()) in header_forms for _, line in table[:10]):
        return None
    if any("单位" in line and re.search(r"单位[:：]\s*(?:千元|万元|亿元|美元)", line) for _, line in table):
        return None
    values = {}
    for key, pattern in (("revenue", r"一[、.]营业总收入"), ("net_profit", r"1[.、]归属于母公司(?:股东|所有者)的净利润")):
        rows = [(p, m) for p,line in table
                if (m := re.fullmatch(pattern + r"\s+(" + _MONEY_CELL + r")\s+(" + _MONEY_CELL + r")", line))]
        if len(rows) != 1:
            return None
        p,m = rows[0]
        if Decimal(m[1].replace(",", "").replace("−", "-")) != Decimal(fields[key]["lower"]):
            return None
        previous = fields[key].get("previous_year")
        if previous is not None and Decimal(m[2].replace(",", "").replace("−", "-")) != Decimal(previous):
            return None
        values[key] = {"page": p, "current": m[1], "prior": m[2]}
    return {"summary_page": net["page"], "heading_page": periods[begin], "statement_cells": values,
            "prior_year_adjustment": "CHECKED_NO"}


def _supplementary_statement_pages(pages, total, page_text):
    """Read only the front table of contents' declared financial section and a bounded local window."""
    if len(pages) < MAX_PAGES or any(_GROUP_INCOME.fullmatch("".join(line.split()))
                                    for _, text in pages for line in text.splitlines()):
        return []
    hints = {int(m[1]) for _, text in pages[:8] for line in text.splitlines()
             if (m := re.fullmatch(r"\s*第[一二三四五六七八九十]+节\s*财务(?:会计)?报告\s*[.…·]{3,}\s*(\d{1,3})\s*", line))}
    if len(hints) != 1:
        return []
    anchor = hints.pop()
    upper = min(MAX_STATEMENT_PAGE, total)
    if not pages[-1][0] < anchor <= upper:
        return []
    first = page_text(anchor - 1)
    if not any(re.fullmatch(r"第[一二三四五六七八九十]+节财务(?:会计)?报告", "".join(line.split()))
               for line in first.splitlines()):
        return []
    for n in range(anchor, min(anchor + 12, upper + 1)):
        text = first if n == anchor else page_text(n - 1)
        if any(_GROUP_INCOME.fullmatch("".join(line.split())) for line in text.splitlines()):
            return [(n, text)] + [(q, page_text(q-1)) for q in range(n+1, min(n+STATEMENT_PAGES, upper+1))]
    return []


def extract(pages, title, category):
    statement_pages = pages
    pages = pages[:MAX_PAGES]
    positions = [[i for i, char in enumerate(page) if not char.isspace()] for page in pages]
    texts = ["".join(page[i] for i in indices) for page, indices in zip(pages, positions)]
    combined = "".join(texts[:4])
    fields = {}
    totals = {"FORECAST", "EXPRESS", "REPORT", "CORRECTION"}
    context = _financial_context(combined, title, category) if category in totals else None
    corrected_report = category == "CORRECTION" and bool(re.search(
        r"(?:年度|季度|半年(?:度)?|季)报告[（(](?:更正|修订)后[)）]", title))
    if context:
        first = texts[0] if texts else ""
        codes = set(re.findall(r"(?:证券|公司)代码[:：](\d{6})(?!\d)", first[:500]))
        if len(codes) == 1:
            context["issuer_security_code"] = codes.pop()
        if corrected_report:
            context["document_role"] = "REVISED_REPORT"
        elif category == "CORRECTION":
            body = "".join(texts)
            if (title.endswith("关于前期会计差错更正及追溯调整的公告")
                    and len(texts) < MAX_PAGES and all(t and len(p) < MAX_TEXT for t, p in zip(texts, pages))):
                from china_stock_sim.market.disclosure_multi_period import statement

                multi = statement(body)
                if multi:
                    context["multi_statement"] = multi
            # A historical allocation is not the reporting period for an earnings signal.
            moves = set(re.findall(
                r"原分摊至(20[0-9]{2})[—–至-](20[0-9]{2})年度的?累计影响(?:金额|数)"
                r"统一调整(?:计入|至)(20[0-9]{2})年度", body))
            if len(moves) == 1:
                first_year, last_year, booked = moves.pop()
                if first_year <= last_year < booked:
                    tables = sorted(set(re.findall(
                        r"(20[0-9]{2})年度(?:合并|母公司)(?:财务)?报表调整如下[:：]", body)))
                    unaffected = sorted(set(re.findall(
                        r"本次更正对(20[0-9]{2})年财务报表数据无影响[。；]", body)))
                    context["allocation_periods"] = {
                        "original_start": first_year, "original_end": last_year,
                        "adjustment_year": booked, "adjustment_tables": tables,
                        "explicit_no_impact": unaffected, "statement_impact": "UNCONFIRMED"}
            if "allocation_periods" in context and 0 < len(pages) < MAX_PAGES and all(
                    t and len(p) < MAX_TEXT for t, p in zip(texts, pages)):
                from china_stock_sim.market.disclosure_restatement import allocation_statement

                proof = allocation_statement(body, context["allocation_periods"])
                if proof:
                    context["allocation_statement"] = proof
            originals = set(re.findall(
                r"于(20\d{2})年(\d{1,2})月(\d{1,2})日披露了(?:公司)?《([^《》]{4,80})》", body))
            if len(originals) == 1:
                year, month, day, original = originals.pop()
                try:
                    published = date(int(year), int(month), int(day)).isoformat()
                except ValueError:
                    published = None
                if published and report_period(original) == context["period_end"] and context["period_end"]:
                    context.update(document_role="CORRECTION_NOTICE", original_title=original,
                                   original_publication_date=published,
                                   names_revised_report=f"更正后的《{original}》" in body)
        elif category == "REPORT":
            context["document_role"] = "ORIGINAL_REPORT"
            if cover := _quarter_cover(pages, title, context):
                context["report_cover"] = cover
    if category == "CORRECTION" and 0 < len(pages) < MAX_PAGES and all(
            page.strip() and len(page) < MAX_TEXT and getattr(page, "number", index) == index
            for index,page in enumerate(pages, 1)):
        from china_stock_sim.market.disclosure_restatement import issuer_statement

        statement = issuer_statement("".join(texts), title)
        if statement and statement["issuer_code"] == context.get("issuer_security_code"):
            context["cost_reclassification"] = statement
    if category == "CORRECTION" and not context.get("cost_reclassification") and (historical := _historical_scope(pages)):
        context["historical_only"] = historical
    for page, content in enumerate(texts, 1):
        physical = getattr(pages[page-1], "number", page)
        if not context or context["review_reason"] in {"CONFLICTING_PERIODS", "MULTIPLE_PERIODS"}:
            break
        header = "".join(texts[max(0, page-2):page])
        following = pages[page] if page < len(pages) and getattr(pages[page], "number", page+1) == physical+1 else ""
        if page > 1 and getattr(pages[page-2], "number", page-1) != physical-1:
            header = content
        layout, recognized = _layout_fields(pages[page-1], header, context["basis"], "REPORT" if corrected_report else category, following)
        for key, data in layout.items():
            fields.setdefault(key, {**data, "page": physical})
        hits = list(METRIC_PATTERN.finditer(content))
        for index, match in enumerate(hits):
            key = match.lastgroup
            if key in fields or key in recognized:
                continue
            segment = content[match.end():hits[index+1].start() if index+1 < len(hits) else
                              match.end()+140]
            if category in {"REPORT", "EXPRESS"} or corrected_report:
                unit = re.search(r"单位[:：]?(亿元|万元|元)", header)
                indices = positions[page-1]
                lo = indices[min(len(indices)-1, match.end())]
                hi = match.end()+len(segment)
                span = pages[page-1][lo:indices[hi] if hi < len(indices) else None]
                span = re.sub(r"[（(]\s*(?:亿元|万元|元)\s*[)）]", "", span)
                value = _table(span, header, unit[1], context["basis"]) if unit else None
            else:
                value = _forecast(segment[:82])
                if value:
                    value["basis"] = context["basis"]
            if value:
                fields[key] = {**value, "page": physical,
                               "excerpt": content[match.start():match.end()+min(135, len(segment))]}
    for value in fields.values():
        value["comparison"] = ("EXPLICIT_PREVIOUS_YEAR" if "previous_year" in value else
                               "GROWTH_ONLY" if "growth_percent" in value else "UNCONFIRMED")
    if context and context["review_reason"] == "BASIS_UNCONFIRMED":
        basis = fields.get("net_profit", {}).get("basis", "UNCONFIRMED")
        if basis != "UNCONFIRMED":
            context.update(basis=basis, review_reason=None)
    restated = bool(re.search("追溯调整|前期差错", combined))
    if context and context.get("document_role") in {"ORIGINAL_REPORT", "REVISED_REPORT"}:
        statement = _statement_basis(statement_pages, context, fields)
        if statement:
            context.update(scope="CONSOLIDATED", restatement="UNSTATED", statement_basis=statement)
            restated = False
    if (category == "CORRECTION" and context and (context.get("multi_statement")
            or title.endswith("前期重大会计差错更正专项说明的审核报告")
            or title.startswith("更正后的") and title.endswith("财务报表及附注"))):
        # A single year on one table is not the period of the whole document.
        fields = {}
        context.update(period_end=None, review_reason="MULTIPLE_PERIODS")
    return {"extractor_version": EXTRACTOR_VERSION,
            "period_end": context["period_end"] if context else None, "financial_context": context,
            "fields": fields,
            "parse_state": "TEXT_FIELDS" if fields else "TEXT_ONLY" if combined else "NO_TEXT",
            "notes": {"restatement_mentioned": restated,
                      "one_off_mentioned": bool(re.search("非经常性损益|一次性", combined))}}


def main():
    try:
        from pypdf import PdfReader

        raw = sys.stdin.buffer.read(PDF_BYTES + 1)
        if len(raw) > PDF_BYTES or not raw.startswith(b"%PDF-"):
            return 2
        reader = PdfReader(io.BytesIO(raw), strict=False)
        count = min(len(reader.pages), MAX_PAGES)
        def page_text(index):
            return (reader.pages[index].extract_text(extraction_mode="layout",
                        layout_mode_scale_weight=1.8) or "")[:MAX_TEXT]
        pages = [(index+1, page_text(index)) for index in range(count)]
        def table_header(text):
            compact = "".join(text.split())
            return ("上年同期" in compact or "年初至报告期末" in compact) and "营业收入" in compact
        if count == MAX_PAGES and not any(table_header(text) for _, text in pages):
            for index in range(count, min(len(reader.pages), 40)):
                text = page_text(index)
                if table_header(text):
                    pages = pages[:MAX_PAGES-2] + [(index+1, text)]
                    if index+1 < min(40, len(reader.pages)):
                        pages.append((index+2, page_text(index+1)))
                    break
        pages.extend(_supplementary_statement_pages(pages, len(reader.pages), page_text))
        sys.stdout.write(json.dumps(pages, ensure_ascii=True))
        return 0
    except Exception:
        return 2


if __name__ == "__main__":
    raise SystemExit(main())


_VISION = r'''import Foundation
import PDFKit
import Vision
let data = FileHandle.standardInput.readDataToEndOfFile()
guard let doc = PDFDocument(data:data) else { exit(2) }
var result=[String]()
for i in 0..<min(doc.pageCount,16) {
    autoreleasepool {
    let page = doc.page(at:i)!
    let img = page.thumbnail(of:NSSize(width:1500,height:2000),for:.mediaBox)
    guard let cg = img.cgImage(forProposedRect:nil,context:nil,hints:nil) else {exit(3)}
    let req = VNRecognizeTextRequest()
    req.recognitionLanguages = ["zh-Hans","en-US"]
    req.recognitionLevel = .accurate
    req.usesLanguageCorrection = false
    do { try VNImageRequestHandler(cgImage:cg,options:[:]).perform([req]) } catch { exit(4) }
    result.append(String((req.results ?? []).compactMap{$0.topCandidates(1).first?.string}.joined(separator:"\n").prefix(16000)))
    }
}
FileHandle.standardOutput.write(try JSONEncoder().encode(result))
'''
