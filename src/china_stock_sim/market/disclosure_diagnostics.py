"""Public, bounded descriptions of required S4 evidence; never a planning decision."""
import re

from .contracts import aware_time

_REQUIRED = {
    "COVERAGE_GAP", "DOCUMENT_PENDING", "DOCUMENT_FIELDS_PENDING", "PDF_PARSER_UNAVAILABLE",
    "MISSING_PDF_ROUTE", "RELATED_DOCUMENT_UNCONFIRMED", "MARKET_INPUT_NOT_COMPLETE", "MARKET_WRITER_BUSY",
    "CANDIDATE_DATA_PENDING", "COMPARABLE_REPORT_PENDING", "MARKET_GAPS",
}
_IDENTIFIER = re.compile(r"[A-Za-z0-9_:.-]{1,100}\Z")
_REASON = re.compile(r"[A-Z][A-Z_0-9]{0,80}\Z")


def required_evidence(result, state, target, now):
    if result.get("state") in {"COMPLETE", "FROZEN"}:
        return []
    progress = result.get("progress") or result
    issues = [i for i in progress.get("issues", ()) if i.get("kind") in _REQUIRED]
    scopes = {tuple(i.get("scope") or ()) for i in issues}
    for item in progress.get("missing_windows") or ():
        scope = (item["market"], item["date"], item["date"])
        if scope not in scopes:
            issues.append({"kind": "COVERAGE_GAP", "scope": scope})
            scopes.add(scope)
    reason = result.get("reason")
    if not issues and reason in {"TRADING_CALENDAR", "DISCOVERY_RANGE_TOO_WIDE"}:
        issues.append({"kind": reason, "scope": [target]})
    cutoff = aware_time(target + "T09:00:00+08:00")
    balance = max(0, int((cutoff - now).total_seconds()))
    output = []
    for issue in issues:
        scope = [v for v in issue.get("scope", ()) if isinstance(v, str) and _IDENTIFIER.fullmatch(v)]
        kind = issue["kind"]
        details = issue.get("evidence_reason") or issue.get("reason")
        reason = details if isinstance(details, str) and _REASON.fullmatch(details) else kind
        row = {"kind": kind, "scope": scope, "reason": reason, "sampled_at": now.isoformat(),
               "cutoff_at": cutoff.isoformat(), "remaining_seconds": balance}
        retry = result.get("next_retry_at") or progress.get("next_retry_at")
        condition = (result.get("wait_reason") or progress.get("wait_reason")
                     or result.get("reason") or progress.get("reason"))
        row["next_retry_at"] = None
        try:
            chance = aware_time(retry) if isinstance(retry, str) else None
        except (ValueError, TypeError):
            chance = None
        if chance and now < chance < cutoff:
            row["next_retry_at"] = chance.isoformat()
        if not balance:
            condition = "CUTOFF_REACHED"
        elif chance and chance >= cutoff:
            condition = "NO_SCHEDULED_CHANCE_BEFORE_CUTOFF"
        elif row["next_retry_at"]:
            condition = "RETRY_AT"
        elif condition == "TARGET_BUDGET_EXHAUSTED":
            condition = "NEW_LOCAL_PROOF_OR_TARGET_CUTOFF"
        elif (kind in {"DOCUMENT_FIELDS_PENDING", "MISSING_PDF_ROUTE", "RELATED_DOCUMENT_UNCONFIRMED"}
              or reason in {"PDF_SIZE_LIMIT", "PDF_FORMAT_INVALID"}):
            condition = "NEW_SOURCE_OR_DOCUMENT_REQUIRED"
        elif not condition or not isinstance(condition, str) or not _REASON.fullmatch(condition):
            condition = "NEXT_ELIGIBLE_SLICE"
        row["next_condition"] = condition
        if kind == "COVERAGE_GAP" and len(scope) == 3:
            latest = next((a for a in reversed(state.get("directory_attempts", ()))
                           if list(a.get("scope", ())) == scope), {})
            if latest:
                row.update(last_page=latest.get("page"), last_source=latest.get("source"),
                           last_result=latest.get("result"), last_purpose=latest.get("purpose"))
                if latest.get("result") == "SOURCE_ERROR":
                    row["last_source_reason"] = latest.get("reason")
                    row["last_operation"] = latest.get("operation")
            progress_pages = [p for p in progress.get("pages", ()) if list(p.get("scope", ())) == scope]
            row["pages"] = [{k: p[k] for k in ("source", "processed", "expected") if k in p}
                            for p in progress_pages]
            if latest.get("result") == "SOURCE_ERROR" and type(latest.get("page")) is int:
                row["pending_page"] = latest["page"]
            else:
                pending = [p for p in row["pages"] if type(p.get("processed")) is int
                           and type(p.get("expected")) is int and p["processed"] < p["expected"]]
                if len(pending) == 1:
                    row["pending_page"] = pending[0]["processed"] + 1
        output.append(row)
    return output
