"""Build bounded Kp market projections for the isolated Strategy Four application."""

import re
from datetime import date, timedelta

from china_stock_sim.common.fees import aware_time, number
from china_stock_sim.common.policies import derive_execution_context
from china_stock_sim.common.wire import to_wire
from china_stock_sim.market.contracts import DataResult
from china_stock_sim.market.signals import _execution_limits
from china_stock_sim.strategies.strategy_four_facts import FINANCIAL, MAIN_BOARD, SHANGHAI, visible

MAX_NEW_ISSUERS = 8
BOARDS = {
    "SH": {"沪市主板", "主板", "MAIN", "SSE_MAIN_A"},
    "SZ": {"深市主板", "主板", "MAIN", "SZSE_MAIN_A"},
}
MAJOR_RISK = re.compile(
    r"公司(?:于\d{4}年\d{1,2}月\d{1,2}日)?已?收到.{0,24}终止上市决定|"
    r"法院(?:已)?裁定.{0,15}受理破产(?:清算|重整)|债券已构成实质性违约"
)
WITHDRAWAL = re.compile(
    r"公司(?:已|现|决定|确认)(?:撤回|撤销|取消披露).{0,32}"
    r"(?:业绩预告|业绩快报|财务报告|定期报告)"
)
UNCERTAIN = re.compile(
    r"尚未|并未|并非|未能|未(?:撤回|撤销|取消|收到|裁定|受理|构成)|"
    r"可能|拟|预计|计划|假设|如果|若|提议|请予"
)


class MarketProjection:
    def __init__(self, market, cutoff):
        self.market, self.cutoff = market, cutoff
        self.evidence, self.cache = [], {}

    def read(self, method, *, prepared_inputs=None, **kwargs):
        kwargs["knowledge_cutoff"] = self.cutoff.isoformat()
        key = method, tuple(sorted(kwargs.items()))
        if key not in self.cache:
            options = (
                kwargs
                if prepared_inputs is None
                else {**kwargs, "prepared_inputs": prepared_inputs}
            )
            result = getattr(self.market, method)(**options)
            self.cache[key] = result
            self.evidence.append(
                {"method": method, "kwargs": kwargs, "result": to_wire(result.as_dict())}
            )
        return self.cache[key]


def _readable(result):
    return result.ready and bool(result.observation_ids)


def _rows(result):
    return result.data if isinstance(result.data, list) else []


def _notice_rows(result):
    return (result.data or {}).get("notices", ()) if isinstance(result.data, dict) else ()


def _trading_dates(result, day, size):
    rows = _rows(result)
    return _readable(result) and len(rows) == size and rows[-1] == day and sorted(set(rows)) == rows


def _close(bar):
    try:
        return number(bar.get("close"), positive=True)
    except ValueError:
        return None


def _flag(value):
    return value in (0, 1, "0", "1") and str(value) in ("1", "0")


def _active_events(events):
    return [
        row
        for row in _rows(events)
        if row.get("status") != "CANCELLED" and row.get("kind") != "NO_DISTRIBUTION"
    ]


def _quote(code, target, as_of, last, meta, sessions, events, coverage, rules):
    reference = _close(last)
    listed = meta.get("listed")
    if (
        not reference
        or not listed
        or listed > as_of
        or last.get("date") != as_of
        or str(last.get("tradestatus")) != "1"
        or not _flag(last.get("isST"))
        or not _readable(coverage)
        or not _readable(events)
        or any(
            (
                row.get("ex_date") in (as_of, target)
                or row.get("ex_date") is None
                and (row.get("status") == "IMPLEMENTED" or row.get("kind") == "COMPLEX")
            )
            for row in _active_events(events)
        )
    ):
        return {"state": "WAITING_DATA"}
    status = {
        "board": meta.get("board"),
        "is_st": str(last["isST"]) == "1",
        "listing_session_number": sum(day >= listed for day in sessions) + 1,
        "listing_session_lower_bound": listed <= sessions[0],
        "special_status_unknown": meta.get("special_status_unknown") is True
        or any(
            meta.get(key) is True for key in ("relisting_first_session", "delisting_first_session")
        ),
    }
    try:
        context = derive_execution_context(rules, code=code, target_session=target, status=status)
        if context["special_status_unknown"] or "limit_rate" not in context:
            return {"state": "WAITING_DATA"}
        tick, rate = (
            number(context["price_tick"], positive=True),
            number(context["limit_rate"], positive=True),
        )
        limits = _execution_limits(reference, tick, rate)
    except (ValueError, ArithmeticError, KeyError):
        return {"state": "WAITING_DATA"}
    if not limits:
        return {"state": "WAITING_DATA"}
    ceiling, floor = limits
    return {
        "state": "READY",
        "reference_close": reference,
        "price_floor": floor,
        "price_ceiling": ceiling,
        "ruleset_hash": context["ruleset_hash"],
        "rule_id": context["rule_id"],
    }


def _related_records(row, records):
    raw = row.get("explicit_related")
    tokens = (raw,) if isinstance(raw, str) else raw if isinstance(raw, list) else ()
    # Only a source's exact id or exact provider-qualified id establishes a link.
    names = {
        item for item in tokens if isinstance(item, str) and re.fullmatch(r"(?:cn:)?\d+", item)
    }
    return {
        r["observation_id"]
        for r in records
        if r.get("source") == row.get("source") and r.get("code") == row.get("code")
        and (r.get("document_id") in names or r.get("document_id", "").removeprefix("cn:") in names)
    }


def _report_corrections(result, cutoff):
    """Bind each notice, its named replacement and one verified original. Never order by row id."""
    if not _readable(result):
        return {}
    rows = _notice_rows(result)
    valid = []
    for row in rows:
        doc = row.get("document") or {}
        context = doc.get("financial_context") or {}
        code = row.get("code", "")
        if (row.get("observation_id") in result.observation_ids and type(doc.get("extractor_version")) is int
                and doc["extractor_version"] >= 4
                and doc.get("catalog_observation_id") == row["observation_id"]
                and visible(row.get("published_at"), cutoff) and visible(row.get("available_at"), cutoff)
                and visible(doc.get("available_at"), cutoff)
                and context.get("issuer_security_code") == code[2:] and len(code) == 8
                and doc.get("pdf", {}).get("_evidence_ref", {}).get("sha256")):
            valid.append((row, context))
    bound = {}
    for notice, ctx in valid:
        if ctx.get("document_role") != "CORRECTION_NOTICE" or not ctx.get("names_revised_report"):
            continue
        scope = [(r, c) for r, c in valid if r["code"] == notice["code"]
                 and r["source"] == notice["source"] and r.get("issuer_id") == notice.get("issuer_id")
                 and c.get("period_end") == ctx["period_end"]]
        title = ctx["original_title"]
        def exact_title(row, suffix=""):
            label = "".join(row.get("title", "").split())
            label = label.replace("（", "(").replace("）", ")")
            for issuer in (row.get("name"), row.get("issuer_name"), row.get("security_name")):
                if issuer:
                    label = label.removeprefix(issuer).lstrip(":：")
            return label == title + suffix
        originals = [r for r,c in scope if c.get("document_role") == "ORIGINAL_REPORT"
                     and r.get("category") == "REPORT" and r.get("date") == ctx["original_publication_date"]
                     and r["date"] < notice["date"] and exact_title(r)]
        revised = [r for r,c in scope if c.get("document_role") == "REVISED_REPORT"
                   and r.get("category") == "CORRECTION" and r["date"] == notice["date"]
                   and any(exact_title(r, suffix) for suffix in ("(更正后)", "(修订后)"))]
        # Candidates with incomplete evidence or duplicate catalog entries also prevent assignment.
        cohort = [r for r in rows if r.get("code") == notice["code"] and r.get("source") == notice["source"]
                  and ((r.get("date") == ctx["original_publication_date"] and exact_title(r))
                       or (r.get("date") == notice["date"] and r.get("category") == "CORRECTION"
                           and ("".join(r.get("title", "").split()).find(title) >= 0)))]
        if len(originals) != 1 or len(revised) != 1 or len(cohort) != 3:
            continue
        orig, replacement = originals[0], revised[0]
        for member in (notice, replacement):
            if member.get("explicit_related") and _related_records(member, rows) != {orig["observation_id"]}:
                break
        else:
            ids = sorted(r["observation_id"] for r in (orig, notice, replacement))
            for r in (notice, replacement):
                bound[r["observation_id"]] = (orig["observation_id"], replacement["observation_id"], ids)
    return bound


def _operating_support(fields, context):
    if context.get("operating_support") == "ONE_OFF":
        return "ONE_OFF"
    recurring = fields.get("recurring_profit", {})
    revenue = fields.get("revenue", {})
    if recurring.get("basis") != revenue.get("basis") or not recurring.get("basis"):
        return None
    try:
        if (
            recurring.get("unit") == revenue.get("unit") == "CNY"
            and recurring.get("precision") in {"POINT", "RANGE"}
            and revenue.get("precision") == "POINT"
            and number(recurring["lower"], positive=True)
            and number(revenue["lower"], positive=True)
            > number(revenue["previous_year"], positive=True)
        ):
            return "SUPPORTED"
    except (ValueError, KeyError):
        return None
    return None


def _confirmed_text(pattern, excerpt):
    return any(
        pattern.search(clause) and not UNCERTAIN.search(clause)
        for clause in re.split(r"[。；;！？]", excerpt)
    )


def _financial_checks(result, bound_events, facts, cutoff):
    rows = _notice_rows(result)
    observed = set(result.observation_ids)
    checks = {}
    corrections = _report_corrections(result, cutoff)
    for row in rows:
        identity = row.get("observation_id")
        document = row.get("document") or {}
        if (
            identity not in observed
            or document.get("catalog_observation_id") != identity
            or not visible(row.get("available_at"), cutoff)
            or not visible(document.get("available_at"), cutoff)
        ):
            continue
        related = _related_records(row, rows) & observed
        bundle = corrections.get(identity)
        if bundle:
            related.add(bundle[0])
        relationships = [
            event for event in bound_events if event.get("trigger_observation_id") in related
        ]
        context = document.get("financial_context") or {}
        excerpt = re.sub(r"\s+", "", document.get("source_excerpt", ""))
        fields = document.get("fields", {})
        check = {
            "available_at": document["available_at"],
            "observation_ids": sorted({identity, *related}),
            "related_observation_ids": sorted(related),
            "related_event_ids": sorted({event["event_id"] for event in relationships}),
            "guidance_history_complete": _readable(result),
            "cash_flow_applicable": facts.get("cash_flow_applicable") is True,
            "scope": context.get("scope"),
        }
        if bundle:
            check["observation_ids"] = sorted(set(check["observation_ids"]) | set(bundle[2]))
            check["revised_report_id"] = bundle[1]
        scope = context.get("scope")
        if (
            scope in {"CONSOLIDATED", "PARENT_ONLY"}
            and not context.get("review_reason")
            and context.get("restatement") == "UNSTATED"
            and not document.get("notes", {}).get("restatement_mentioned")
        ):
            check["accounting_basis"] = "UNADJUSTED_AS_REPORTED"
            support = _operating_support(fields, context)
            if support:
                check["operating_support"] = support
        if row.get("category") == "RISK" and _confirmed_text(MAJOR_RISK, excerpt):
            check["holding_effect"] = "MAJOR_RISK"
        elif (
            row.get("category") == "WITHDRAWAL" and related and _confirmed_text(WITHDRAWAL, excerpt)
        ):
            check["holding_effect"] = "WITHDRAWN"
        elif row.get("category") == "CORRECTION" and related:
            stages = {item.get("category") for item in rows if item["observation_id"] in related}
            if len(stages) == 1 and stages <= {"FORECAST", "REPORT", "EXPRESS"}:
                check["correction_stage"] = next(iter(stages))
                check["new_event_after"] = sorted(
                    {
                        event["event_id"]
                        for event in relationships
                        if event["status"] in {"FILLED", "ENDED"}
                    }
                )
        checks[identity] = check
    return checks


def _holding_notices_reviewed(result, checks):
    if not _readable(result):
        return False
    return all(
        (check := checks.get(row["observation_id"], {}))
        and (
            (row["category"] in FINANCIAL - {"CORRECTION"} and check.get("accounting_basis"))
            or check.get("holding_effect")
            or check.get("correction_stage")
        )
        for row in _notice_rows(result)
    )


def _security(
    projection,
    code,
    target,
    as_of,
    window,
    eligibility_window,
    rules,
    disclosure_start,
    end,
    exposures,
    held,
):
    sessions = window.data
    meta = projection.read("security", code=code)
    events = projection.read("events", code=code)
    coverage = projection.read("event_coverage", code=code, start=sessions[0], end=as_of)
    price = projection.read("prices", code=code, start=sessions[0], end=as_of)
    disclosures = projection.read(
        "disclosures", code=code, start=disclosure_start, end=end, limit=500, complete=True
    )
    raw, facts = _rows(price), meta.data if isinstance(meta.data, dict) else {}
    last = next((r for r in reversed(raw) if r.get("date") == as_of and r.get("code") == code), {})
    support = dict(window=window, prices=price, events=events, event_coverage=coverage)
    adjusted = projection.read(
        "signal_prices",
        code=code,
        as_of=as_of,
        size=len(sessions),
        prepared_inputs={
            **support,
            "code": code,
            "as_of": as_of,
            "size": len(sessions),
            "knowledge_cutoff": projection.cutoff.isoformat(),
        },
    )
    qualification_start = (
        eligibility_window.data[0] if _trading_dates(eligibility_window, as_of, 121) else None
    )
    listed, board, delisted = facts.get("listed"), facts.get("board"), facts.get("delisted")
    boards = BOARDS[code[:2]]
    prohibited = (
        board is not None
        and board not in boards
        or facts.get("source_status") == 0
        or facts.get("status") in {"delisted", "DELISTED"}
        or delisted
        and delisted <= target
        or listed
        and qualification_start
        and listed > qualification_start
        or str(last.get("isST")) == "1"
        or any(
            row.get("kind") == "COMPLEX" and (not row.get("ex_date") or row["ex_date"] >= as_of)
            for row in _active_events(events)
        )
    )
    known = (
        _readable(meta)
        and facts.get("code") == code
        and board in boards
        and facts.get("eligibility_known") is True
        and facts.get("source_status") == 1
        and listed
        and qualification_start
        and listed <= qualification_start
        and _readable(price)
        and _readable(coverage)
        and _readable(adjusted)
        and str(last.get("isST")) == "0"
    )
    quote = {"state": "WAITING_DATA"}
    if (
        _readable(meta)
        and facts.get("code") == code
        and facts.get("eligibility_known") is True
        and facts.get("source_status") == 1
        and not (delisted and delisted <= target)
        and _readable(price)
    ):
        quote = _quote(code, target, as_of, last, facts, sessions, events, coverage, rules)
    checks = _financial_checks(disclosures, exposures, facts, projection.cutoff)
    return {
        "code": code,
        "name": facts.get("name", code),
        "close": last.get("close"),
        "raw_bars": raw,
        "eligibility": "EXCLUDED" if prohibited else "READY" if known else "UNAVAILABLE",
        "eligibility_proof": {
            "scope": "S4_MAIN_BOARD",
            "code": code,
            "target_session": target,
            "knowledge_cutoff": projection.cutoff.isoformat(),
            "observation_ids": sorted(
                set(
                    meta.observation_ids
                    + price.observation_ids
                    + eligibility_window.observation_ids
                    + coverage.observation_ids
                )
            ),
        },
        "adjusted_close": {r["date"]: r["adjusted_close"] for r in _rows(adjusted)}
        if adjusted.ready
        else {},
        "quote": quote,
        "disclosures": to_wire(disclosures.as_dict()),
        "source_checks": checks,
        "holding_review_complete": held and _holding_notices_reviewed(disclosures, checks),
    }


def holding_window_start(start, prior_plan):
    prior = (
        aware_time(prior_plan["input_cutoff"]).astimezone(SHANGHAI).date().isoformat()
        if prior_plan
        else start
    )
    earliest = (date.fromisoformat(start) - timedelta(days=370)).isoformat()
    return max(min(start, prior), earliest), prior >= earliest


def assemble_market(projection, target, day, positions, pending, event_state, rules, *, discovery_sessions=3):
    every_session = projection.read("calendar_operation", operation="window", day=day, size=121)
    small = (
        every_session
        if _trading_dates(every_session, day, 121)
        else projection.read("calendar_operation", operation="window", day=day, size=20)
    )
    if not _trading_dates(small, day, 121 if small is every_session else 20):
        return None
    sessions = small.data
    last_twenty = sessions[-20:]
    short_window = DataResult("READY", last_twenty, observation_ids=small.observation_ids)
    start, end = sessions[-3], projection.cutoff.date().isoformat()
    # The public market query is bounded to a 14-day difference; old-window
    # gaps stay visible and do not stop separately evidenced holding decisions.
    if (date.fromisoformat(end) - date.fromisoformat(start)).days <= 14:
        markets = {
            market: projection.read("disclosures", market=market, start=start, end=end, limit=500, complete=True)
            for market in ("SH", "SZ")
        }
    else:
        markets = {
            market: DataResult(
                "WAITING_DATA", issues=({"kind": "DISCOVERY_WINDOW_EXCEEDS_SOURCE_BOUND"},)
            )
            for market in ("SH", "SZ")
        }
    index = projection.read("prices", code="SH000300", start=last_twenty[0], end=day, index=True)
    held = {row["code"] for row in positions}
    unresolved = {row["code"] for row in pending}
    history = event_state["entry_history"]
    priority = held | unresolved | {row["code"] for row in history if row["status"] == "OPEN"}
    found = {}
    if all(_readable(scope) for scope in markets.values()):
        for venue, scope in markets.items():
            for row in _notice_rows(scope):
                code = row.get("code", "")
                if (
                    MAIN_BOARD.fullmatch(code)
                    and code.startswith(venue)
                    and code not in priority
                    and row.get("category") in FINANCIAL
                ):
                    key = (row["published_at"], code, row["document_id"])
                    found[code] = max(key, found.get(code, key))
    selected = sorted(found, key=found.get, reverse=True)[:MAX_NEW_ISSUERS]
    earlier = {}
    if discovery_sessions == 5 and all(_readable(scope) for scope in markets.values()):
        earlier_start = sessions[-5]
        earlier_end = (date.fromisoformat(start) - timedelta(days=1)).isoformat()
        if (date.fromisoformat(earlier_end) - date.fromisoformat(earlier_start)).days <= 14:
            earlier = {venue: projection.read("disclosures", market=venue, start=earlier_start,
                       end=earlier_end, limit=500, complete=True) for venue in ("SH", "SZ")}
        if len(earlier) == 2 and all(_readable(scope) for scope in earlier.values()):
            optional = {}
            for venue, scope in earlier.items():
                for row in _notice_rows(scope):
                    code = row.get("code", "")
                    if (MAIN_BOARD.fullmatch(code) and code.startswith(venue)
                            and code not in priority and code not in found and row.get("category") in FINANCIAL):
                        key = (row["published_at"], code, row["document_id"])
                        optional[code] = max(key, optional.get(code, key))
            selected.extend(sorted(optional, key=optional.get, reverse=True)[:MAX_NEW_ISSUERS-len(selected)])
    issuer_start = (date.fromisoformat(start) - timedelta(days=500)).isoformat()
    holding_start, full_holding_range = holding_window_start(start, event_state.get("prior_plan"))
    securities = {}
    for code in [*sorted(priority), *selected]:
        if not MAIN_BOARD.fullmatch(code):
            continue
        own = [row for row in history if row["code"] == code]
        window_start = holding_start if code in held | unresolved else issuer_start
        securities[code] = _security(
            projection,
            code,
            target,
            day,
            short_window,
            every_session,
            rules,
            window_start,
            end,
            own,
            code in held,
        )
        if not full_holding_range:
            securities[code]["holding_review_complete"] = False
    return {
        "sessions": sessions,
        "securities": securities,
        "selected_new_issuers": selected,
        **({"earlier_discovery": {venue: to_wire(value.as_dict()) for venue, value in earlier.items()}}
           if discovery_sessions == 5 else {}),
        "discovery": {market: to_wire(result.as_dict()) for market, result in markets.items()},
        "benchmark": {
            "state": "READY" if _readable(index) else "WAITING_DATA",
            "adjusted_close": {r["date"]: r["close"] for r in _rows(index)},
        },
    }
