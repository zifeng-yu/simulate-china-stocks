"""Point-in-time announcement evaluation for the information-driven strategy."""

import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from china_stock_sim.common.fees import aware_time, session_date

FINANCIAL = {"FORECAST", "EXPRESS", "REPORT", "CORRECTION"}
MAIN_BOARD = re.compile(r"(?:SH60[0135]|SZ00[0123])\d{3}")
SHANGHAI = ZoneInfo("Asia/Shanghai")


def decimal(value):
    if isinstance(value, (bool, float)):
        raise ValueError("财务数值须为有限十进制数")
    try:
        parsed = Decimal(value)
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("财务数值无效") from exc
    if not parsed.is_finite():
        raise ValueError("财务数值须为有限十进制数")
    return parsed


def visible(value, cutoff):
    try:
        return aware_time(value) <= cutoff
    except ValueError:
        return False


def reference_ids(values):
    return tuple(sorted({value for value in values if isinstance(value, str) and value})) \
        if isinstance(values, (tuple, list)) else ()


def discovery_window(markets, start, end, cutoff):
    """Verify this exact window, allowing distinct verified daily records."""
    expected, days = {}, []
    current, stop = date.fromisoformat(start), date.fromisoformat(end)
    while current <= stop:
        days.append(current.isoformat())
        current += timedelta(days=1)
    for market in ("SH", "SZ"):
        result = markets.get(market, {})
        data = result.get("data") or {}
        proofs = set(reference_ids(result.get("observation_ids")))
        qualifying = [row for row in data.get("coverage", ()) if row.get("code") == market
                      and row.get("complete") is True and row.get("observation_id") in proofs
                      and visible(row.get("available_at"), cutoff)]
        if (result.get("state") != "READY" or not days or
                any(not any(row.get("start", "~") <= day <= row.get("date", "")
                            for row in qualifying) for day in days)):
            return None
        for row in data.get("notices", ()):
            code = row.get("code")
            if (isinstance(code, str) and MAIN_BOARD.fullmatch(code) and code.startswith(market)
                    and row.get("category") in FINANCIAL and start <= row.get("date", "") <= end
                    and row.get("observation_id") in proofs and visible(row.get("available_at"), cutoff)):
                expected.setdefault(code, set()).add(row["observation_id"])
    return expected


@dataclass(frozen=True)
class Notice:
    row: dict
    check: dict
    references: tuple[str, ...]
    document: dict | None

    @property
    def identity(self):
        return self.row["observation_id"]

    @property
    def published(self):
        return aware_time(self.row["published_at"])

    @property
    def category(self):
        return self.row["category"]

    @property
    def period(self):
        try:
            return session_date((self.document or {}).get("period_end"))
        except ValueError:
            return None

    def metric(self, name):
        field = (self.document or {}).get("fields", {}).get(name, {})
        if field.get("unit") != "CNY" or field.get("precision") not in {"POINT", "RANGE"}:
            return None
        if field.get("basis") not in {"SINGLE_QUARTER", "YEAR_TO_DATE"}:
            return None
        try:
            low, high = decimal(field["lower"]), decimal(field["upper"])
        except (KeyError, ValueError):
            return None
        return (low, high) if low <= high else None

    def basis(self, name):
        document = self.document or {}
        scope = (document.get("financial_context") or {}).get("scope")
        verified_scope = self.check.get("scope")
        if scope not in {"CONSOLIDATED", "PARENT_ONLY"}:
            scope = verified_scope
        elif verified_scope is not None and verified_scope != scope:
            return None
        field = document.get("fields", {}).get(name, {})
        accounting = self.check.get("accounting_basis")
        if (scope not in {"CONSOLIDATED", "PARENT_ONLY"} or not isinstance(accounting, str)
                or not accounting or not self.metric(name)):
            return None
        return scope, accounting, field["basis"]

    def comparison(self, name, prior_reports):
        basis = self.basis(name)
        measure = self.metric(name)
        if basis is None or measure is None or measure[0] != measure[1]:
            return None
        field = self.document["fields"][name]
        try:
            previous = decimal(field["previous_year"])
        except (KeyError, ValueError):
            if not self.period:
                return None
            year = int(self.period[:4])-1
            try:
                day = session_date(f"{year:04d}{self.period[4:]}")
            except ValueError:
                return None
            preceding = next((r for r in prior_reports if r.period == day
                              and r.basis(name) == basis and r.published < self.published), None)
            if preceding is None:
                return None
            predecessor = preceding.metric(name)
            if not predecessor or predecessor[0] != predecessor[1]:
                return None
            previous = predecessor[0]
            return measure[0], previous, preceding.references
        return measure[0], previous, self.references


def notices(item, code, cutoff):
    result = item.get("disclosures", {})
    proof = set(reference_ids(result.get("observation_ids")))
    potential, unresolved, identities = [], False, set()
    for row in (result.get("data") or {}).get("notices", ()):
        identity = row.get("observation_id")
        if (row.get("code") != code or identity not in proof or identity in identities
                or not visible(row.get("available_at"), cutoff)
                or not visible(row.get("published_at"), cutoff)):
            continue
        if aware_time(row["published_at"]).astimezone(SHANGHAI).date().isoformat() != row.get("date"):
            continue
        identities.add(identity)
        document = row.get("document")
        if (not document or document.get("catalog_observation_id") != identity
                or not visible(document.get("available_at"), cutoff)
                or not (document.get("pdf", {}).get("_evidence_ref", {}).get("sha256"))):
            document = None
        check = (item.get("source_checks") or {}).get(identity, {})
        checks = set(reference_ids(check.get("observation_ids")))
        if document is None or identity not in checks or not visible(check.get("available_at"), cutoff):
            check, checks = {}, set()
        potential.append(Notice(row, check, tuple(sorted({identity, *checks})), document))
    ranked = sorted(potential, key=lambda r: (r.published, aware_time(r.row["available_at"]), r.identity),
                    reverse=True)
    selected, versions, aliases = [], set(), {}
    for current in ranked:
        version = current.row.get("document_id") or current.identity
        if version in versions:
            continue
        versions.add(version)
        key = current.row.get("possible_same_announcement")
        if key and key in aliases:
            earlier = aliases[key]
            fields = ("net_profit", "recurring_profit", "revenue", "operating_cash")
            corrections_agree = (current.category != "CORRECTION" or
                current.document is not None and earlier.document is not None and
                current.document.get("pdf", {}).get("_evidence_ref", {}).get("sha256") ==
                earlier.document.get("pdf", {}).get("_evidence_ref", {}).get("sha256") and
                current.document.get("financial_context") == earlier.document.get("financial_context") and
                current.document.get("source_excerpt") == earlier.document.get("source_excerpt"))
            if (corrections_agree and current.period == earlier.period and current.category == earlier.category
                    and current.check.get("operating_support") == earlier.check.get("operating_support")
                    and all(current.metric(m) == earlier.metric(m) and
                            current.basis(m) == earlier.basis(m) for m in fields)):
                continue
            unresolved = True
        elif key:
            aliases[key] = current
        selected.append(current)
    return selected, unresolved, identities


def _after(new, old):
    """A date-only timestamp cannot establish same-day precedence without a verified link."""
    if new.row["date"] == old.row["date"] and "DATE" in {
            new.row.get("publication_precision"), old.row.get("publication_precision")}:
        return old.identity in reference_ids(new.check.get("related_observation_ids"))
    return new.published > old.published


def _same_basis(new, old, metric):
    basis = new.basis(metric)
    return basis is not None and basis == old.basis(metric)


def _operating_improvement(latest, reports):
    revenue = latest.comparison("revenue", reports)
    profit = latest.comparison("recurring_profit", reports)
    if revenue and revenue[1] > 0 and revenue[0] > 0:
        if revenue[0] > revenue[1] or (profit and profit[0]*revenue[1] > profit[1]*revenue[0]):
            return revenue[2]
    cash = latest.comparison("operating_cash", reports)
    if cash and latest.check.get("cash_flow_applicable") is True and cash[0] > 0 and cash[0] > cash[1]:
        return cash[2]
    return None


def _historical_group(current, records, protected):
    if protected or current.category != "CORRECTION" or not current.check.get("guidance_history_complete"):
        return ()
    cohort = [r for r in records if r.row["date"] == current.row["date"] and r.category == "CORRECTION"]
    evidence, checked = set(), set()
    pending = [current]
    while pending:
        peer = pending.pop()
        if peer.identity in checked:
            continue
        checked.add(peer.identity)
        info = ((peer.document or {}).get("financial_context") or {}).get("historical_only") or {}
        years = info.get("years") or []
        if (not years or not all(re.fullmatch(r"20\d{2}", y) and y < peer.row["date"][:4] for y in years)
                or not peer.check.get("guidance_history_complete") or peer.check.get("related_event_ids")):
            return ()
        linked = peer.row.get("explicit_related") or []
        if not isinstance(linked, list):
            linked = [linked]
        for token in linked:
            if not isinstance(token, str):
                return ()
            matches = [r for r in records if r.row.get("source") == peer.row.get("source")
                       and token in {r.row.get("document_id"), (r.row.get("document_id") or "").removeprefix("cn:")}]
            if len(matches) != 1 or matches[0] not in cohort:
                return ()
            pending.extend(matches)
        for title in info.get("referenced_titles", []):
            matches = [r for r in records if r.row.get("title") == title]
            if len(matches) != 1 or matches[0] not in cohort:
                return ()
            pending.extend(matches)
        evidence.update(peer.references)
    return tuple(sorted(evidence))


def entry_signal(records, expected, start, stop, *, protected=False, historical_evidence=None):
    """Return a ranked fact-based candidate or its reproducible exclusion reason."""
    fresh = [r for r in records if r.category in FINANCIAL and r.identity in expected
             and start <= r.row["date"] <= stop]
    if not fresh:
        return None, "CURRENT_NOTICE_UNAVAILABLE"
    independent = []
    for current in fresh:
        proof = _historical_group(current, records, protected)
        if proof:
            if historical_evidence is not None:
                historical_evidence.update(proof)
            continue
        replacement = current.check.get("revised_report_id")
        if replacement and replacement != current.identity and any(
                other.identity == replacement and other.check.get("revised_report_id") == replacement
                for other in fresh):
            continue
        independent.append(current)
    if not independent:
        return None, "HISTORICAL_RESTATEMENT_ONLY"
    # A missing or ambiguous amendment may supersede any event for this issuer.
    if any(r.document is None or not r.period for r in independent):
        return None, "FINANCIAL_DOCUMENT_UNAVAILABLE"
    if any(r.category == "CORRECTION" and not r.check.get("correction_stage") for r in independent):
        return None, "CORRECTION_STAGE_UNCONFIRMED"
    for item in independent:
        if item.category != "CORRECTION":
            continue
        links = item.row.get("explicit_related") or []
        for token in links if isinstance(links, list) else [links]:
            if not isinstance(token, str) or not any(r.document and r.row.get("source") == item.row.get("source")
                    and token in {r.row.get("document_id"), (r.row.get("document_id") or "").removeprefix("cn:")}
                    for r in records):
                return None, "WITHDRAWAL_OR_LINK_PENDING"
    # Same-period, date-only versions with no verified precedence cannot choose a winner.
    for idx, item in enumerate(independent):
        if any(other.period == item.period and not _after(item, other) and not _after(other, item)
               for other in independent[idx+1:]):
            return None, "GUIDANCE_HISTORY_UNCONFIRMED"
    reasons = []
    for current in independent:
        if any(other.period == current.period and _after(other, current) for other in independent):
            continue
        signal, reason = _event_signal(current, records, start, stop)
        if signal:
            return signal, None
        reasons.append(reason)
    if not reasons:
        return None, "GUIDANCE_HISTORY_UNCONFIRMED"
    return None, next((r for r in reasons if r in UNRESOLVED_EVENT), reasons[0])


UNRESOLVED_EVENT = {"FINANCIAL_DOCUMENT_UNAVAILABLE", "CORRECTION_STAGE_UNCONFIRMED",
                    "WITHDRAWAL_OR_LINK_PENDING", "GUIDANCE_HISTORY_UNCONFIRMED",
                    "FINANCIAL_BASIS_UNCONFIRMED", "GUIDANCE_NOT_COMPARABLE",
                    "UPGRADE_OPERATING_SUPPORT_UNCONFIRMED", "TWO_REPORT_COMPARISONS_UNAVAILABLE"}


def _event_signal(current, records, start, stop):
    if current.document is None or current.period is None:
        return None, "FINANCIAL_DOCUMENT_UNAVAILABLE"
    if current.category == "CORRECTION" and current.check.get("correction_stage") not in {
            "FORECAST", "EXPRESS", "REPORT"}:
        return None, "CORRECTION_STAGE_UNCONFIRMED"
    for alert in records:
        if (alert.category == "RISK" and start <= alert.row["date"] <= stop
                and alert.check.get("holding_effect") == "MAJOR_RISK"):
            return None, "CONFIRMED_MATERIAL_RISK"
        if alert.category == "WITHDRAWAL" and _after(alert, current):
            linked = reference_ids(alert.check.get("related_observation_ids"))
            if not linked or current.identity in linked:
                return None, "WITHDRAWAL_OR_LINK_PENDING"

    possible_guides = [r for r in records if r is not current
                       and (r.category == "FORECAST" or r.check.get("correction_stage") == "FORECAST")
                       and r.period in {None, current.period}
                       and r.row["date"] <= current.row["date"]]
    if any(not _after(current, r) and not _after(r, current) for r in possible_guides):
        return None, "GUIDANCE_HISTORY_UNCONFIRMED"
    guides = [r for r in possible_guides if r.period == current.period and _after(current, r)]
    # The two-report route requires the most recent formal period. A verified
    # amendment to an older report cannot meet it; no amount comparison is needed
    # when the complete prior guidance history also rules out the upgrade route.
    if (not possible_guides and current.check.get("guidance_history_complete") is True
            and current.check.get("revised_report_id") == current.identity
            and any(r.document and r.category == "REPORT" and r.period and r.period > current.period
                    for r in records)):
        return None, "NEW_REPORT_NOT_MOST_RECENT"
    trigger = current.metric("net_profit")
    if not trigger or current.basis("net_profit") is None:
        return None, "FINANCIAL_BASIS_UNCONFIRMED"
    if guides:
        prior = guides[0]
        if any(_after(current, r) and _after(r, prior) and r.period is None for r in possible_guides):
            return None, "GUIDANCE_HISTORY_UNCONFIRMED"
        if any(alert.category == "WITHDRAWAL" and _after(alert, prior) and _after(current, alert)
               and (not reference_ids(alert.check.get("related_observation_ids"))
                    or prior.identity in reference_ids(alert.check.get("related_observation_ids")))
               for alert in records):
            return None, "WITHDRAWAL_OR_LINK_PENDING"
        preceding = prior.metric("net_profit")
        if not preceding or preceding[1] <= 0 or not _same_basis(current, prior, "net_profit"):
            return None, "GUIDANCE_NOT_COMPARABLE"
        if preceding[0] <= trigger[0] <= trigger[1] <= preceding[1]:
            return None, "WITHIN_PRIOR_GUIDANCE"
        if trigger[0] <= preceding[1]:
            return None, "UPGRADE_NOT_STRICT"
        recurring, former = current.metric("recurring_profit"), prior.metric("recurring_profit")
        if (not recurring or not former or recurring[0] <= 0 or recurring[0] < former[0]
                or not _same_basis(current, prior, "recurring_profit")
                or current.check.get("operating_support") != "SUPPORTED"):
            return None, "UPGRADE_OPERATING_SUPPORT_UNCONFIRMED"
        return {"notice": current, "mode": "EARNINGS_UPGRADE",
                "improvement": (trigger[0]-preceding[1])/preceding[1],
                "reference_range": trigger,
                "evidence": sorted(set(current.references + prior.references))}, None

    ambiguous = any(r.period is None and not _after(r, current) for r in possible_guides)
    if ambiguous or current.check.get("guidance_history_complete") is not True:
        return None, "GUIDANCE_HISTORY_UNCONFIRMED"
    if current.category != "REPORT" and current.check.get("revised_report_id") != current.identity:
        return None, "TWO_FORMAL_REPORTS_REQUIRED"
    reports = [r for r in records if (r.category == "REPORT" or r is current) and r.period
               and (r is current or _after(current, r))]
    if any(r.category == "REPORT" and r.period and r.period > current.period for r in records):
        return None, "NEW_REPORT_NOT_MOST_RECENT"
    earlier = max((r for r in reports if r.period < current.period), key=lambda r: r.period, default=None)
    if earlier is None:
        return None, "TWO_FORMAL_REPORTS_REQUIRED"
    first, second = (r.comparison("recurring_profit", reports) for r in (current, earlier))
    if not first or not second:
        return None, "TWO_REPORT_COMPARISONS_UNAVAILABLE"
    if any(not (new > old > 0) for new, old, _ in (first, second)):
        return None, "TWO_POSITIVE_COMPARABLE_IMPROVEMENTS_REQUIRED"
    operating = _operating_improvement(current, reports)
    if not operating or current.check.get("operating_support") == "ONE_OFF":
        return None, "SUSTAINED_OPERATING_SUPPORT_REQUIRED"
    return {"notice": current, "mode": "SUSTAINED_IMPROVEMENT",
            "improvement": (first[0]-first[1])/first[1],
            "reference_range": trigger,
            "evidence": sorted(set(current.references + earlier.references + first[2] + second[2]
                                   + operating))}, None
