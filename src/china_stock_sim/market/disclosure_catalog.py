"""Normalize bounded issuer and exchange disclosure pages into auditable facts."""

import json
import re
from datetime import datetime
from math import ceil
from zoneinfo import ZoneInfo

from china_stock_sim.market.providers.disclosures import attachment
from china_stock_sim.market.storage import digest

SHANGHAI = ZoneInfo("Asia/Shanghai")
MARKETS = {"SH": ("sse", "shmb"), "SZ": ("szse", "szmb")}
MAIN = {"SH": r"60[0135]\d{3}", "SZ": r"00[0123]\d{3}"}
B_SHARE = {"SH": r"900\d{3}", "SZ": r"20\d{4}"}
CORE = {"FORECAST", "EXPRESS", "REPORT", "CORRECTION", "WITHDRAWAL", "RISK"}


def is_annual_report_accountability_policy(title):
    """Match the named governance document, keeping composite/ambiguous notices in scope."""
    subject = (r"(?:(?:年报|年度报告)信息披露重大差错责任追究(?:管理)?(?:制度|办法)"
               r"|(?:董事会)?审计委员会年报工作规程|独立董事年报工作制度)")
    version = r"(?:[（(](?:[0-9]{4}年(?:[0-9]{1,2}月(?:[0-9]{1,2}日)?)?)?修订(?:稿|版)?[）)])?"
    normalized = re.sub(r"\s+", "", title)
    # Exchange titles may prefix the issuer's short name. Do not discard an
    # operative qualifier (e.g. “更正公告：”) or a compound announcement.
    named = rf"(?:(?:{subject}|《{subject}》){version}|关于修订《{subject}》的公告)"
    if re.fullmatch(named, normalized):
        return True
    # Only a short issuer label or a complete company name can precede the document.
    match = re.fullmatch(
        rf"([一-鿿A-Za-z0-9*]{{2,34}}?)[:：]?({named})", normalized)
    if not match:
        return False
    prefix = match[1]
    return ((len(prefix) <= 10 or prefix.endswith("股份有限公司"))
            and not re.search(r"公告|更正|修正|修订|风险|差错|撤回|业绩|报告|关于|预告|年报|补充|取消|撤销|暨|及|与|说明|财务|快报|季报|半年报|澄清|会计|致歉|变更|调整", prefix))


def catalog_title(title):
    return re.sub(r"\s+", "", title).translate(str.maketrans("（）：", "():"))


def classify(title):
    if re.search(r"撤回|取消披露|撤销此前", title):
        return "WITHDRAWAL"
    if re.search(r"立案|处罚|退市|债务逾期|违约|风险警示|无法表示意见|否定意见", title):
        return "RISK"
    if is_annual_report_accountability_policy(title):
        return "OTHER"
    # M&A adviser reports and their revisions are not issuer financial corrections.
    if re.search(r"财务顾问报告|法律意见书|董事会决议|监事会决议", title):
        return "OTHER"
    financial_subject = (
        r"业绩(?:预告|快报|修正|更正)|(?:季度|年度)报告|[一三]季报|年报|财务(?:报告|报表)|会计差错"
    )
    if re.search(r"更正|修正|修订", title) and re.search(financial_subject, title):
        return "CORRECTION"
    if re.search(r"业绩(?:预告|预增|预减|预亏|预计|扭亏)|(?:预计|预告)(?:扭亏|续亏)", title):
        return "FORECAST"
    if "业绩快报" in title:
        return "EXPRESS"
    if re.search(r"(?:季度报告|[一三]季报|年报|年度报告|半年报|中报|半年度报告)$", title):
        return "REPORT"
    return "OTHER"


def page_params(source, market, start, end, page, *, issuer=None):
    if source == "cninfo":
        column, board = MARKETS[market]
        return {"pageSize": 30, "tabName": "fulltext", "stock": issuer or "",
                "searchkey": "", "secid": "", "category": "", "trade": "",
                "sortName": "announcementId", "sortType": "desc",
                "isHLtitle": "false", "column": column, "plate": "" if issuer else board,
                "pageNum": page, "seDate": f"{start}~{end}"}
    if source == "sse":
        return {"isPagination": "true", "productId": (issuer or "").split(",")[0],
                "keyWord": "", "securityType": "0101", "reportType2": "", "reportType": "ALL",
                "beginDate": start, "endDate": end, "pageHelp.pageSize": 25,
                "pageHelp.pageNo": page, "pageHelp.beginPage": page, "pageHelp.endPage": page,
                "pageHelp.cacheSize": 1}
    if source == "szse" and not issuer:
        return {"seDate": [start, end], "channelCode": ["listedNotice_disc"],
                "pageSize": 30, "pageNum": page}
    raise ValueError("不支持该公告查询范围")


def normal_page(body, source, market, start, end, page, *, code=None):
    if source == "cninfo":
        total, more, originals = body["totalRecordNum"], body["hasMore"], body["announcements"]
        if body["totalAnnouncement"] != total or type(more) is not bool:
            raise ValueError("巨潮分页字段不一致")
        size = 30
    elif source == "sse":
        total, originals, size = body["pageHelp"]["total"], body["result"], 25
        more = None
    else:
        total, originals, size = body["announceCount"], body["data"], 30
        more = None
    if type(total) is not int or total < 0 or total > 20_000:
        raise ValueError("公告总数无效或超出核验范围")
    count = max(1, ceil(total / size))
    if originals is None and total == 0:
        originals = []
    if (not isinstance(originals, list) or page > count
            or len(originals) != min(size, max(0, total - (page-1)*size))
            or (more is not None and more != (page < count))):
        raise ValueError("公告分页不完整或来源正在变更")
    rows, identities = [], []
    for row in originals:
        if source == "cninfo":
            aid, symbols, title, path, org = (row["announcementId"], [row["secCode"]],
                row["announcementTitle"], row.get("adjunctUrl"), row.get("orgId"))
            if not str(row["pageColumn"]).startswith(market):
                raise ValueError("巨潮返回非请求市场")
            epoch = row["announcementTime"]
            if type(epoch) is not int:
                raise ValueError("公告时间无效")
            observed = datetime.fromtimestamp(epoch/1000, SHANGHAI)
            links = row.get("associateAnnouncement")
        elif source == "sse":
            aid, symbols, title, path = (row["URL"], [row["SECURITY_CODE"]], row["TITLE"],
                                         row["URL"])
            observed = datetime.fromisoformat(row["SSEDATE"]).replace(tzinfo=SHANGHAI)
            org, links = None, None
        else:
            aid, symbols, title, path = row["annId"], row["secCode"], row["title"], row["attachPath"]
            observed = datetime.fromisoformat(row["publishTime"]).replace(tzinfo=SHANGHAI)
            org, links = None, None
        if not isinstance(title, str) or not title.strip() or not isinstance(symbols, list):
            raise ValueError("来源公告字段无效")
        aid = str(aid) if aid is not None else ""
        if not aid or (source != "sse" and not aid.isdigit()):
            raise ValueError("来源公告身份无效")
        day = observed.date().isoformat()
        if not start <= day <= end:
            raise ValueError("来源公告日期超出所查范围")
        if code and symbols != [code[2:]]:
            raise ValueError("个股查询返回了其他证券")
        identities.append([aid, symbols, title, observed.isoformat(), path, org, links])
        for symbol in symbols:
            if not isinstance(symbol, str) or not re.fullmatch(MAIN[market], symbol):
                if source == "cninfo":
                    # The main-board route can include B shares. Count their
                    # original identities for parity, but do not publish them
                    # as A-share facts. Unexpected codes still invalidate the page.
                    if code or not isinstance(symbol, str) or not re.fullmatch(B_SHARE[market], symbol):
                        raise ValueError("巨潮主板查询返回非主板证券")
                continue
            published = observed.isoformat()
            try:
                if path:
                    attachment(source, path)
            except ValueError:
                path = None
            document_id = ("sse:" + digest(aid) if source == "sse" else
                           ("cn:" if source == "cninfo" else "szse:") + aid)
            rows.append({"code": market + symbol, "date": day, "document_id": document_id,
                         "source": source, "title": title[:800], "category": classify(title),
                         "published_at": published,
                         "publication_precision": "DATE" if observed.hour == observed.minute ==
                         observed.second == observed.microsecond == 0 else "SOURCE_TIMESTAMP",
                         "attachment_path": path, "issuer_id": org, "explicit_related": links})
    # A full feed may contain irrelevant boards; they still count toward page integrity.
    keys = [digest(pair[:2]) for pair in identities]
    if len(set(keys)) != len(keys):
        raise ValueError("公告页存在重复身份")
    return {"total": total, "page_count": count, "identity_keys": keys,
            "signature": digest(identities), "times": [item[3] for item in identities], "rows": rows}


def saved_page(raw, source, code, start, end, index):
    params = raw["params"]
    issuer = params.get("stock") if source == "cninfo" else params.get("productId")
    if (bool(issuer) != (len(code) > 2) or issuer and issuer.split(",")[0] != code[2:]
            or raw["provider"] != source
            or params != page_params(source, code[:2], start, end, index, issuer=issuer)):
        raise ValueError("公告分页原件与查询范围不一致")
    value = normal_page(json.loads(raw["raw_text"]), source, code[:2], start, end, index,
                        code=code if len(code) > 2 else None)
    if value["signature"] != raw["page_signature"]:
        raise ValueError("公告分页原件签名不一致")
    return value


def same_membership(before, after, source, cutoff, planning_cutoff=None):
    """Only CNINFO declares an ID sort independent of title and publication time."""
    if before["total"] != after["total"] or before["identity_keys"] != after["identity_keys"]:
        return False
    if before["signature"] == after["signature"]:
        return True
    if source != "cninfo":
        return False
    for old, new in zip(before["times"], after["times"], strict=True):
        left, right = datetime.fromisoformat(old), datetime.fromisoformat(new)
        if (left.date() != right.date() or (left <= cutoff) != (right <= cutoff)
                or planning_cutoff and (left < planning_cutoff) != (right < planning_cutoff)):
            return False
    return True
