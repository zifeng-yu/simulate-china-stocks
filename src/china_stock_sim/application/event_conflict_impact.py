"""Read-only account exposure to a source conflict at its distribution record date."""
from datetime import date
from sqlite3 import Error as SQLiteError


def conflict_impact(ledger, accounts, day, conflicts):
    summaries = []
    for conflict in conflicts:
        affected, unknown = [], []
        code, event_id, record_day = conflict["code"], conflict["event_id"], conflict.get("record_date")
        for account in accounts:
            try:
                cases = ledger.corporate_action_cases(account, code=code)
                cases = [c for c in cases if c.get("status") != "MERGED"]
                aliases = set(conflict.get("event_ids") or [event_id])
                if any(set(c["event_ids"]) & aliases for c in cases):
                    affected.append(account)
                elif any(c.get("proposal_date") == conflict["proposal_date"] for c in cases
                         if conflict.get("proposal_date")):
                    unknown.append(account)
                elif not conflict.get("proposal_date") and any(
                        c.get("record_date") == record_day and record_day
                        or (c.get("event") or {}).get("ex_date") == conflict.get("ex_date") and conflict.get("ex_date")
                        or not c.get("record_date") and not (c.get("event") or {}).get("ex_date") for c in cases):
                    unknown.append(account)
                elif not record_day or date.fromisoformat(record_day) > date.fromisoformat(day):
                    unknown.append(account)
                elif any(lot["quantity"] > 0 for lot in ledger.lots(account, record_day, code=code)):
                    affected.append(account)
            except (OSError, ValueError, TypeError, KeyError, RuntimeError, AttributeError, SQLiteError):
                unknown.append(account)
        exposure = "AFFECTED" if affected else ("UNKNOWN" if unknown or not accounts else "NO_EXPOSURE_IDENTIFIED")
        summaries.append({**conflict, "affected_accounts": affected, "unknown_accounts": unknown,
                          "impact_scope": exposure})
    return summaries
