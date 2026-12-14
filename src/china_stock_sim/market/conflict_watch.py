"""Count equal economic disagreements under the market writer lock; authoritative raw jobs remain intact."""
from .storage import digest, read_json, write_json


def value_fingerprint(event, details):
    legs = [{key: leg.get(key) for key in ("provider", "terms", "tax_facts")}
            for leg in event.get("evidence", ())]
    def canonical(value):
        if isinstance(value, list):
            return sorted((canonical(v) for v in value), key=digest)
        if isinstance(value, dict):
            return {k: canonical(v) for k, v in value.items()
                    if k not in {"raw_reference", "fetched_at", "available_at"}}
        return value
    return digest(canonical({"code": event["code"], "event": event["event_id"], "details": details,
                             "record_date": event.get("record_date"), "status": event.get("status"),
                             "conflict_evidence": event.get("conflict_evidence", []), "legs": legs}))


def update_conflict_watch(root, code, events, job_id, at, *, complete):
    """The market writer serializes each call. Absence can resolve only this fully checked code."""
    rows = []
    for event in events:
        details = event.get("conflicts") or []
        if not details:
            continue
        rows.append({"code": code, "event_id": event["event_id"], "details": details,
                     "record_date": event.get("record_date"), "proposal_date": event.get("proposal_date"),
                     "ex_date": event.get("ex_date"),
                     "event_ids": sorted({event["event_id"], *(e["event_id"] for e in event.get("evidence", ())
                                                               if e.get("event_id"))}),
                     "value_fingerprint": value_fingerprint(event, details)})
    try:
        path = root
        for bit in ("data", "state", "market-conflicts", digest(code) + ".json"):
            path = path / bit
            if path.is_symlink():
                raise ValueError("invalid conflict counter")
        state = {}
        if path.exists():
            if path.stat().st_size > 512 * 1024:
                raise ValueError("conflict counter exceeds limit")
            record = read_json(path)
            state = record["body"]
            if record["sha256"] != digest(state):
                raise ValueError("conflict counter checksum")
        changed = False
        present = {row["event_id"] for row in rows}
        if complete:
            for key, entry in state.items():
                if key not in present and entry["current"] is not None:
                    entry["current"] = None
                    changed = True
        output = []
        for row in rows:
            key = row["value_fingerprint"]
            entry = state.setdefault(row["event_id"], {"values": {}, "current": None})
            is_new = entry["current"] != key
            entry["current"] = key
            counts = entry["values"].setdefault(key, {"occurrences": 0, "first_seen_at": at})
            if counts.get("last_job_id") != job_id:
                counts.update(occurrences=counts["occurrences"] + 1, last_seen_at=at, last_job_id=job_id)
                changed = True
            if counts["last_seen_at"] != at:
                counts["last_seen_at"] = at
                changed = True
            changed |= is_new
            output.append(({**row, **{k: counts[k] for k in ("occurrences", "first_seen_at", "last_seen_at")}}, is_new))
        if changed:
            write_json(path, {"body": state, "sha256": digest(state)})
        return output
    except (OSError, ValueError, RecursionError, KeyError, TypeError):
        return [({**row, "occurrences": None, "first_seen_at": None, "last_seen_at": at}, True) for row in rows]
