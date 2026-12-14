"""Public diagnostic projection of the latest applicable workflow receipts."""
import re

_TOKEN = re.compile(r"[A-Za-z0-9_:.+-]{1,128}\Z")


def _safe(value):
    return value if isinstance(value, str) and _TOKEN.fullmatch(value) else None


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _strings(items):
    return [v for v in items if _safe(v)] if isinstance(items, (list, tuple)) else []


def _evidence(row):
    fields = ("kind", "reason", "sampled_at", "cutoff_at", "next_retry_at", "next_condition",
              "last_source", "last_result", "last_purpose", "last_source_reason", "last_operation")
    return {**{k: _safe(row.get(k)) for k in fields}, "scope": _strings(row.get("scope")),
            **{k: _count(row.get(k)) for k in ("remaining_seconds", "last_page", "pending_page")},
            "pages": [{"source": _safe(p.get("source")), "processed": _count(p.get("processed")),
                       "expected": _count(p.get("expected"))} for p in (row.get("pages") or [])
                      if isinstance(p, dict)]}


def _conflict(row):
    return {**{k: _safe(row.get(k)) for k in ("code", "event_id", "record_date", "value_fingerprint",
                                               "first_seen_at", "last_seen_at", "impact_scope")},
            "occurrences": _count(row.get("occurrences")),
            **{k: _strings(row.get(k)) for k in ("details", "affected_accounts", "unknown_accounts")}}


def phase_fields(phase, source):
    """Whitelist fields before the journal projection can enter the HTML or publication bundle."""
    if not isinstance(source, dict):
        return {}
    if phase == "strategy_four" and isinstance(source.get("required_evidence"), list):
        return {"required_evidence": [_evidence(row) for row in source["required_evidence"] if isinstance(row, dict)]}
    if phase == "data" and isinstance(source.get("event_conflict_summary"), list):
        return {"event_conflict_summary": [_conflict(row) for row in source["event_conflict_summary"] if isinstance(row, dict)],
                "event_conflict_checked_codes": [v for v in _strings(source.get("event_conflict_checked_codes"))
                                                 if re.fullmatch(r"(SH|SZ|BJ)[0-9]{6}", v)]}
    return {}


def trading_diagnostics(phases, day, target, fourth):
    """Call with chronological phase rows already visible at the status sample."""
    required, conflicts = [], {}
    for phase in phases:
        if (phase.get("session") != day or phase.get("target_session") != target
                or phase.get("state") in {"RUNNING", "UNKNOWN", "INTERRUPTED"}):
            continue
        result = phase.get("result") or {}
        if (phase.get("phase") == "strategy_four"
                and phase.get("account_id") == (fourth or {}).get("account_id")
                and (fourth or {}).get("state") not in {"COMPLETE", "DISABLED"}
                and isinstance(result.get("required_evidence"), list)):
            required = [_evidence(row) for row in result["required_evidence"] if isinstance(row, dict)]
        if isinstance(result.get("event_conflict_summary"), list):
            checked = set(_strings(result.get("event_conflict_checked_codes")))
            conflicts = {k: v for k, v in conflicts.items() if k[0] not in checked}
            for raw in result["event_conflict_summary"]:
                if isinstance(raw, dict):
                    row = _conflict(raw)
                    if row["code"] and row["event_id"]:
                        conflicts[row["code"], row["event_id"]] = row
    return {"required_evidence": required, "event_conflict_summary": list(conflicts.values())}
