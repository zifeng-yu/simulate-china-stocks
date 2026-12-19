"""Same-market-index storage and as-of reads for Strategy Four disclosures."""

import re
import sqlite3
from collections import Counter
from datetime import date, timedelta

from china_stock_sim.market.contracts import DataResult, aware_time, session_date
from china_stock_sim.market.disclosure_catalog import (
    CORE,
    MARKETS,
    SHANGHAI,
    catalog_title,
    is_annual_report_accountability_policy,
    saved_page,
)
from china_stock_sim.market.disclosure_text import quarter_report_period
from china_stock_sim.market.quality import normalize_code
from china_stock_sim.market.repository import CorruptData, MarketRepository, timestamp
from china_stock_sim.market.storage import digest

IDENTITY = ("code", "document_id")
COVERAGE_IDENTITY = ("code", "date", "start")


def digest_row(row):
    return digest({k: v for k, v in row.items()
                   if k not in {"available_at", "revises_observation_id"}})


def source_match_key(row):
    title = catalog_title(row["title"]).replace(":", "")
    return [row["code"], row["date"], row["category"], title]


def _issuer_contains_pairs(directory, pairs):
    """Each issuer member must be the identity of its own feed, in either direction."""
    members = set(directory["payload"]["member_ids"])
    return bool(pairs) and all(
        sum(r["observation_id"] in members for r in pair) == 1
        and any(r["source"] == directory["provider"] and r["observation_id"] in members for r in pair)
        for pair in pairs.values())


def related_tokens(value):
    """Return source IDs and a separate flag for unresolved or ambiguous objects."""
    tokens = []
    invalid = False
    for item in value if isinstance(value, list) else [value]:
        if isinstance(item, dict):
            fields = [item[k] for k in ("announcementId", "document_id", "id") if k in item]
            if not fields or any(isinstance(v, (dict, list)) for v in item.values()):
                invalid = True
        else:
            fields = [item]
        ids = set()
        for field in fields:
            if type(field) is int and field > 0:
                field = str(field)
            if not isinstance(field, str) or not field.strip():
                invalid = True
                continue
            ids.add(field.strip())
        if len(ids) != 1:
            invalid = True
        tokens.extend(sorted(ids))
    return list(dict.fromkeys(tokens)), invalid


def _linked_ids(rows):
    """Keep malformed references pending locally and protect identifiable targets."""
    linked = set()
    for row in rows:
        value = row.get("explicit_related")
        if not value:
            continue
        linked.add(row["observation_id"])
        tokens, invalid = related_tokens(value)
        linked.update(token.removeprefix("cn:") for token in tokens)
        if invalid:
            linked.update(re.findall(r"[A-Za-z0-9_-]+", str(value)))
    return linked


def _protected_link(row, linked):
    return (row["observation_id"] in linked
            or (row.get("document_id") or "").removeprefix("cn:") in linked)


def _directory_index(directory, rows):
    """Index only exact, unique, immutable directory metadata. No PDF equivalence is inferred."""
    payload = directory["payload"]
    members = payload.get("member_ids", [])
    if (not payload.get("complete") or not payload.get("source_rows") or not members
            or payload.get("core_rows") != len(members) or len(set(members)) != len(members)):
        return {}
    result = {}
    unsafe = set()
    for identity in members:
        r = rows.get(identity)
        if (not r or r["source"] != directory["provider"] or r["code"] != directory["code"]
                or not payload["start"] <= r["date"] <= payload["date"]):
            return {}
        if r.get("explicit_related") or r.get("revises_observation_id") or not r.get("attachment_path"):
            unsafe.add(r["date"])
        key = (r["date"], r["category"], catalog_title(r["title"]), r["published_at"], r["publication_precision"])
        if key in result:
            unsafe.add(r["date"])
        result[key] = r
    return {k: v for k, v in result.items() if k[0] not in unsafe}


def report_title_fields(notice, document):
    """Project the verified issuer's cover title alongside its unaltered directory label."""
    if document is None:
        return {}
    row, body = notice["payload"], document["payload"]
    ctx = body.get("financial_context") or {}
    cover = ctx.get("report_cover") or {}
    title = cover.get("title")
    period = quarter_report_period(row["title"])
    pdf_sha = ((body.get("pdf") or {}).get("_evidence_ref") or {}).get("sha256")
    if (not period or row["category"] != "REPORT" or body.get("category") != "REPORT"
            or body.get("catalog_observation_id") != notice["id"] or body.get("code") != row["code"]
            or body.get("document_id") != row["document_id"] or body.get("date") != row["date"]
            or ctx.get("issuer_security_code") != row["code"][2:] or not row.get("issuer_id")
            or ctx.get("document_role") != "ORIGINAL_REPORT" or ctx.get("period_end") != period
            or cover.get("page") != 1 or not isinstance(title, str)
            or quarter_report_period(title) != period or not re.fullmatch(r"[a-f0-9]{64}", pdf_sha or "")):
        return {}
    return {"title": title, "catalog_title": row["title"], "title_source": {
        "document_observation_id": document["id"], "pdf_sha256": pdf_sha, "page": 1}}


def _ambiguous_originals(rows):
    # A missing body on one of two plausible originals must not turn its peer
    # into the unique financial original simply because the peer has a cover.
    originals = Counter()
    correction_keys = set()
    for row in rows:
        identity = row["code"], row["source"]
        if row["category"] == "REPORT":
            period = quarter_report_period(row.get("catalog_title", row["title"]))
            if period:
                originals[(*identity, row["date"], period)] += 1
        if row["category"] == "CORRECTION":
            ctx = (row["document"] or {}).get("financial_context") or {}
            if ctx.get("document_role") == "CORRECTION_NOTICE" and ctx.get("names_revised_report"):
                period = quarter_report_period(ctx.get("original_title") or "")
                if period:
                    correction_keys.add((*identity, ctx.get("original_publication_date"), period))
    return [{"kind": "AMBIGUOUS_ORIGINAL_REPORT", "scope": list(key)}
            for key in sorted(correction_keys) if originals[key] > 1]


class DisclosureStore:
    def __init__(self, root):
        self.repo = MarketRepository(root)

    def core_notices(self, notices):
        """Verify and omit obsolete governance classifications from the current core projection."""
        included, excluded = [], []
        for notice in notices:
            row = notice["payload"]
            if row["category"] == "CORRECTION" and is_annual_report_accountability_policy(row["title"]):
                excluded.append(notice["id"])
            else:
                included.append(notice)
        if excluded:
            self.repo.by_ids(excluded)
        return included, excluded

    def coverage(self, code, start, end, cutoff=None, *, verify=True):
        rows = self.repo.select("disclosure_coverage", code=code, start=end, end=end,
                                cutoff=cutoff, verify=verify)
        return next((row for row in rows if row["payload"]["start"] == start), None)

    @staticmethod
    def expired_market_snapshot(row, point):
        """A morning snapshot cannot seal an evening decision, even on cache hits."""
        if row["code"] not in MARKETS or row["session"] != point.date().isoformat():
            return False
        stamp = aware_time(row["fetched_at"]).astimezone(SHANGHAI)
        evening = point.replace(hour=18, minute=10, second=0, microsecond=0)
        return stamp < evening <= point or point - stamp > timedelta(hours=2)

    def _same_originals(self, code, day, left, right, cutoff, proofs):
        """Allow different catalog IDs only for a unique, verified pair per original."""
        if not left or len(left) != len(right):
            return False
        docs = {r["payload"]["catalog_observation_id"]: r
                for r in self.documents(code, day, day, cutoff=cutoff)}
        def index(ids):
            result = {}
            for row in self.repo.by_ids(sorted(ids)):
                body = row["payload"]
                doc = docs.get(row["id"], {}).get("payload")
                if (row["code"] != code or row["session"] != day
                        or aware_time(row["available_at"]) > aware_time(cutoff)
                        or body.get("explicit_related") or body.get("revises_observation_id")
                        or not doc or doc["document_id"] != body["document_id"]):
                    return None
                key = tuple(source_match_key(body))
                sha = doc["pdf"]["_evidence_ref"]["sha256"]
                if key in result or not sha:
                    return None
                result[key] = (body["published_at"], body["publication_precision"], sha)
            return result
        first = index(left)
        if not first or first != index(right):
            return False
        if proofs is not None:
            proofs.update(left | right)
            proofs.update(docs[k]["id"] for k in left | right)
        return True

    def _issuer_directory(self, code, start, end, cutoff):
        candidates = self.repo.select("disclosure_coverage", code=code, start=end,
                                      cutoff=cutoff, verify=False)
        eligible = (r for r in candidates if r["payload"]["start"] <= start and r["payload"].get("complete"))
        return max(eligible, key=lambda r: (aware_time(r["available_at"]), r["session"] == end,
                                           r["payload"]["start"] == start), default=None)

    def issuer_notices(self, notices, code, start, end, cutoff, directory=None):
        """Exclude only superseded observations absent from both verified views."""
        if not notices:
            return notices, []
        if directory is None:
            directory = self._issuer_directory(code, start, end, cutoff)
        if (not directory or directory["code"] != code or not directory["payload"].get("complete")
                or "source_rows" not in directory["payload"]):
            return notices, []
        own = set(directory["payload"]["member_ids"])
        unlisted = [r["session"] for r in notices if r["id"] not in own]
        if not unlisted:
            return notices, []
        first = max(start, directory["payload"]["start"], min(unlisted))
        days = self.repo.select("disclosure_coverage", code=code[:2], start=first, end=end,
                                cutoff=cutoff, verify=False)
        daily = {r["session"]: r for r in days if r["payload"]["start"] == r["session"]
                 and r["payload"].get("complete") and "source_rows" in r["payload"]}
        keep, proofs = [], set()
        for row in notices:
            day = daily.get(row["session"])
            if (not day or row["session"] > directory["session"] or row["id"] in own
                    or row["id"] in day["payload"]["member_ids"]
                    or aware_time(row["available_at"]) > min(aware_time(directory["fetched_at"]),
                                                             aware_time(day["fetched_at"]))):
                keep.append(row)
                continue
            proofs.update((day["id"], directory["id"]))
        if proofs:
            self.repo.by_ids(sorted(proofs))
        return keep, sorted(proofs)

    def issuer_current(self, row, cutoff, *, proofs=None):
        """Reopen an issuer window when newer daily membership changes for this code."""
        if not row or row["code"] in MARKETS or "source_rows" not in row["payload"]:
            return True
        code, end = row["code"], row["session"]
        first = max(row["payload"]["start"], (date.fromisoformat(end) - timedelta(days=14)).isoformat())
        days = self.repo.select("disclosure_coverage", code=code[:2], start=first, end=end,
                                cutoff=cutoff, verify=False)
        own = None
        for day in days:
            if (day["payload"]["start"] != day["session"] or "source_rows" not in day["payload"]
                    or aware_time(day["fetched_at"]) <= aware_time(row["fetched_at"])):
                continue
            members = self.repo.by_ids(day["payload"]["member_ids"]) if day["payload"]["member_ids"] else []
            ids = {r["id"] for r in members if r["code"] == code}
            if own is None:
                own = self.repo.by_ids(row["payload"]["member_ids"]) if row["payload"]["member_ids"] else []
            prior = {r["id"] for r in own if r["session"] == day["session"]}
            if row["provider"] == day["provider"]:
                if prior != ids:
                    return False
            elif prior or ids:
                if not self._same_originals(code, day["session"], prior, ids, cutoff, proofs):
                    return False
                self.repo.by_ids([day["id"]])
                if proofs is not None:
                    proofs.add(day["id"])
        return True

    def current_coverage(self, code, start, end, cutoff, *, verify=False):
        row = self.coverage(code, start, end, cutoff, verify=verify)
        if row and row["payload"].get("complete") is True:
            stamp = aware_time(row["fetched_at"]).astimezone(SHANGHAI)
            point = aware_time(cutoff).astimezone(SHANGHAI)
            fetched, observed = stamp.date(), point.date()
            if self.expired_market_snapshot(row, point) or not self.issuer_current(row, cutoff):
                return None
            if fetched > date.fromisoformat(end) or fetched == observed == date.fromisoformat(end):
                return row
        return None

    def incremental_coverage(self, code, start, end, cutoff):
        """Extend a verified issuer window by one day using same-feed main-board proofs."""
        if code in MARKETS or not re.fullmatch(r"(?:SH60[0135]|SZ00[0123])\d{3}", code):
            return []
        prior = (date.fromisoformat(end) - timedelta(days=1)).isoformat()
        if prior < start:
            return []
        candidates = self.repo.select("disclosure_coverage", code=code, start=prior, end=prior,
                                      cutoff=cutoff, verify=False)
        base = next((c for c in candidates if c["payload"]["start"] <= start
                     and c["provider"] == "cninfo" and c["payload"].get("complete")), None)
        if not base or not base["payload"].get("source_rows"):
            return []
        base, = self.repo.by_ids([base["id"]])
        original = self.repo.by_ids(base["payload"]["member_ids"]) if base["payload"]["member_ids"] else []
        if any(r["code"] != code or r["kind"] != "disclosure" or aware_time(r["available_at"]) > aware_time(cutoff)
               for r in original):
            return []
        previous_ids = {r["id"] for r in original if start <= r["session"] <= prior}
        current = self.repo.select("disclosure", code=code, start=start, end=prior, cutoff=cutoff, verify=False)
        if previous_ids != {r["id"] for r in current}:
            return []
        tail = []
        for day in (prior, end):
            part = self.current_coverage(code[:2], day, day, cutoff, verify=True)
            if not part or part["provider"] != base["provider"] or "source_rows" not in part["payload"]:
                return []
            # Do not hide additions, revisions, withdrawals or cross-feed conflicts on the seam.
            actual = self.repo.select("disclosure", code=code, start=day, end=day, cutoff=cutoff)
            ids = {r["id"] for r in actual}
            members = self.repo.by_ids(part["payload"]["member_ids"]) if part["payload"]["member_ids"] else []
            if ids != {r["id"] for r in members if r["code"] == code}:
                return []
            if day == prior and ids != {r["id"] for r in original if r["session"] == prior}:
                return []
            tail.append(part)
        return [base, *tail]

    def publish_catalog(self, code, start, end, page_refs, pages, checks, *, source, fetched_at, available_at,
                        boundaries=None):
        if not pages:
            raise ValueError("公告窗口缺少首页")
        identities = [key for page in pages for key in page["identity_keys"]]
        total = pages[0]["total"]
        if (len(pages) != pages[0]["page_count"] or len(page_refs) != len(pages)
                or len(set(page_refs)) != len(pages) or any(p["total"] != total for p in pages)
                or len(identities) != total or len(set(identities)) != total):
            raise ValueError("公告目录分页不完整")
        # Bind the selected pages and both independent boundary reads once at publication.
        edges = {}
        stamps = {}
        with self.repo.validation_scope():
            for index, (ref, page) in enumerate(zip(page_refs, pages, strict=True), 1):
                raw = self.repo.read_validated_raw(ref)
                if saved_page(raw, source, code, start, end, index) != page:
                    raise ValueError("公告页与捕获原件不符")
                stamps[ref] = raw["fetched_at"]
            for index in {1, len(pages)}:
                for ref in (checks if boundaries is None else [boundaries[index][0]]):
                    if ref not in checks:
                        continue
                    raw = self.repo.read_validated_raw(ref)
                    try:
                        checked = saved_page(raw, source, code, start, end, index)
                    except (KeyError, ValueError, TypeError):
                        continue
                    if checked == pages[index-1]:
                        edges[index] = ref
                        break
            if set(edges) != {1, len(pages)}:
                raise ValueError("公告目录缺少稳定边界")
        observed = [(ref, row) for ref, page in zip(page_refs, pages, strict=True)
                    for row in page["rows"] if row["category"] in CORE]
        if code in MARKETS:
            existing = [row for row in self.repo.select("disclosure", start=start, end=end,
                                                       cutoff=available_at, verify=False)
                        if row["code"].startswith(code)]
        else:
            existing = self.repo.select("disclosure", code=code, start=start, end=end, cutoff=available_at, verify=False)
        known = {(r["code"], r["payload"]["document_id"]): r for r in existing}
        # Only write rows that changed. Coverage preserves the fresh source checks even
        # when every member already exists.
        ids = []
        by_page = {}
        for ref, row in observed:
            previous = known.get((row["code"], row["document_id"]))
            if previous and digest_row(previous["payload"]) == digest_row(row):
                ids.append(previous["id"])
                continue
            if previous:
                row = {**row, "revises_observation_id": previous["id"]}
            known_at = max(aware_time(available_at), aware_time(row["published_at"])).isoformat()
            by_page.setdefault(ref, []).append({**row, "available_at": known_at})
        envelopes = {}
        for ref in by_page:
            stamp = stamps[ref]
            envelopes[ref] = {"provider": source, "fetched_at": stamp, "dependencies": [ref]}

        with self.repo.writer(), self.repo.connection(write=True) as connection:
            for ref, batch in by_page.items():
                ids.extend(self.repo.put("disclosure", batch, envelopes[ref],
                                         key_fields=IDENTITY, connection=connection))
            payload = {"code": code, "date": end, "start": start,
                       "source": source, "source_rows": pages[0]["total"],
                       "in_scope_rows": sum(len(p["rows"]) for p in pages),
                       "core_rows": len(ids), "complete": True, "available_at": available_at,
                       "member_ids": sorted(ids), "page_count": len(pages),
                       "ordered_identity_sha256": digest(identities)}
            return self.repo.put("disclosure_coverage", [payload],
                                 {"provider": source, "fetched_at": fetched_at,
                                  "dependencies": list(dict.fromkeys(page_refs + checks))},
                                 key_fields=COVERAGE_IDENTITY, connection=connection)[0]

    def documents(self, code, start, end, *, cutoff=None, verify=True):
        return self.repo.select("disclosure_document", code=code, start=start, end=end,
                                cutoff=cutoff, verify=verify)

    def attestation_current(self, document, cutoff):
        historical = (document["payload"].get("financial_context") or {}).get("historical_only") or {}
        if not historical.get("attestation_ref"):
            return True
        day = document["session"]
        coverage = self.current_coverage(document["code"][:2], day, day, cutoff)
        return bool(coverage and historical.get("coverage_ref") == coverage["raw_ref"])

    def _historical_directory_rows(self, rows, cutoff, proof, directory):
        # Select the active catalog's entry only for old, unparsed index rows.
        # Current events, body comparisons and explicit links stay on the normal path.
        data = directory["payload"]
        if directory["provider"] not in {"sse", "cninfo"} or not directory["code"].startswith("SH"):
            return rows
        boundary = (date.fromisoformat(data["date"]) - timedelta(days=14)).isoformat()
        linked = _linked_ids(rows)

        def eligible(row):
            return (row["category"] == "CORRECTION" and row["date"] < boundary
                    and row.get("possible_same_announcement") and row.get("document") is None
                    and not _protected_link(row, linked))
        if not any(eligible(r) for r in rows):
            return rows
        indexed = {r["observation_id"]: r for r in rows}
        current = _directory_index(directory, indexed)
        if not current:
            return rows
        candidates = self.repo.select("disclosure_coverage", code=directory["code"], start=boundary,
                                      end=data["date"], cutoff=cutoff, latest=False, verify=False)
        peers = [c for c in candidates if {directory["provider"], c["provider"]} == {"cninfo", "sse"}
                 and c["payload"]["start"] <= data["start"]]
        if not peers:
            return rows
        newest = max(c["available_at"] for c in peers)
        latest = [c for c in peers if c["available_at"] == newest]
        if len(latest) != 1:
            return rows
        peer, = self.repo.by_ids([latest[0]["id"]])
        # Consecutive trading days shift the 500-day window. Compare common dates.
        overlap = {k: r for k, r in current.items() if k[0] <= peer["payload"]["date"]}
        # A same-feed issuer and daily view can retire the other feed's recent
        # IDs. Use their sealed metadata only for the full overlap comparison.
        # Never return those IDs as current notices or use their document fields.
        missing = set(peer["payload"]["member_ids"]) - indexed.keys()
        if missing:
            if len(missing) > len(current):
                return rows
            for notice in self.repo.by_ids(sorted(missing)):
                if (notice.get("kind") != "disclosure" or notice["code"] != directory["code"]
                        or notice["session"] < boundary or aware_time(notice["available_at"]) > aware_time(cutoff)):
                    return rows
                indexed[notice["id"]] = {**notice["payload"], "observation_id": notice["id"]}
        linked = _linked_ids(indexed.values())
        other = _directory_index(peer, indexed)
        # A different day cannot prove or invalidate an otherwise unique match.
        changed_days = {key[0] for key in overlap.keys() ^ other.keys()}
        counts = Counter(r.get("possible_same_announcement") for r in rows)
        omitted = set()
        for key, active in overlap.items():
            if key[0] in changed_days:
                continue
            old = other[key]
            if (not eligible(active) or not eligible(old)
                    or active["possible_same_announcement"] != old["possible_same_announcement"]
                    or counts[active["possible_same_announcement"]] != 2):
                continue
            active["directory_alias"] = {"observation_id": old["observation_id"],
                                         "directory_id": peer["id"], "source": old["source"]}
            omitted.add(old["observation_id"])
        if omitted:
            proof.append(peer["id"])
            proof.extend(sorted(missing))
        return [r for r in rows if r["observation_id"] not in omitted]

    def _allocation_pairs(self, rows, cutoff, proof, coverage):
        from china_stock_sim.market.disclosure_restatement import (
            allocation_groups,
            same_feed_groups,
        )

        days = {r["date"] for r in rows if ((r.get("document") or {}).get("financial_context")
                or {}).get("allocation_statement")}
        omit = set()
        linked = _linked_ids(rows)
        for day in sorted(days):
            # Only documents claiming an allocation role belong to this check.
            # Unrelated corrections stay in the result for their own review.
            cohort = []
            for row in rows:
                if row["date"] != day or row["category"] != "CORRECTION":
                    continue
                doc = row.get("document") or {}
                if ((doc.get("financial_context") or {}).get("allocation_statement")
                        or doc.get("scan_identifiers")
                        or "前期会计差错更正" in catalog_title(row.get("title") or "")):
                    cohort.append(row)
            if (not cohort or any(_protected_link(r, linked) or r.get("revises_observation_id") for r in cohort)
                    or not coverage or not coverage[0]["payload"].get("complete")
                    or not coverage[0]["payload"]["start"] <= day <= coverage[0]["payload"]["date"]):
                continue
            directory = self.current_coverage(cohort[0]["code"][:2], day, day, cutoff, verify=True)
            if not directory:
                continue
            if directory["provider"] == coverage[0]["provider"] and all(
                    row["source"] == directory["provider"] for row in cohort):
                groups = same_feed_groups(cohort, directory, coverage[0])
            else:
                groups = allocation_groups(cohort, directory)
                if groups and not all(_issuer_contains_pairs(coverage[0], pair) for pair in groups):
                    continue
            if not groups:
                continue
            proof.append(directory["id"])
            for pairs in groups:
                for primary, peer in pairs.values():
                    sibling = next(r for r, _ in pairs.values() if r is not primary)
                    context = primary["document"].get("financial_context") or {}
                    fact = context.get("allocation_statement") or sibling["document"]["financial_context"]["allocation_statement"]
                    periods = fact["periods"]
                    scope = {"years": [periods["adjustment_year"], *periods["explicit_no_impact"]],
                             "paired_observation_id": sibling["observation_id"],
                             "statement": "仅确认追溯范围，历史金额及影响口径未调和",
                             "report_number": fact["report_number"], "paired_sha256": sorted(pairs),
                             "directory_id": directory["id"]}
                    primary["document"] = {**primary["document"], "financial_context": {
                        **context, "historical_only": scope}}
                    if peer is None:
                        continue
                    primary["confirmed_catalog_aliases"] = [{"source": peer["source"],
                        "observation_id": peer["observation_id"], "document_id": peer["document_id"],
                        "directory_observation_id": directory["id"]}]
                    omit.add(peer["observation_id"])
        return [r for r in rows if r["observation_id"] not in omit]

    def _canonical_attested_notices(self, rows, cutoff, proof_ids):
        """Keep the sealed directory's identity for one proved, identical historical filing."""
        groups = {}
        for row in rows:
            if row.get("possible_same_announcement") and row["category"] == "CORRECTION":
                groups.setdefault(row["possible_same_announcement"], []).append(row)
        omit = set()
        for group in groups.values():
            if len(group) != 2 or any(r.get("explicit_related") or not r.get("document") for r in group):
                continue
            left, right = (r["document"] for r in group)
            context = left.get("financial_context") or {}
            historical = context.get("historical_only") or {}
            if (not historical.get("attestation_ref") or not context.get("cost_reclassification")
                    or context.get("issuer_security_code") != group[0]["code"][2:]
                    or not left.get("pdf", {}).get("_evidence_ref", {}).get("sha256")
                    or any(left.get(k) != right.get(k) for k in
                           ("pdf", "financial_context", "source_excerpt", "fields", "extractor_version", "period_end"))):
                continue
            first = group[0]
            directory = self.current_coverage(first["code"][:2], first["date"], first["date"], cutoff)
            if not directory or historical.get("coverage_ref") != directory["raw_ref"]:
                continue
            members = set(directory["payload"]["member_ids"])
            listed = [row for row in group if row["observation_id"] in members]
            if len(listed) != 1 or directory["provider"] != listed[0]["source"]:
                continue
            primary, = listed
            alias = next(r for r in group if r is not primary)
            # An explicit source-local reference must remain resolvable.
            if any(r["source"] == alias["source"] and r.get("explicit_related") for r in rows):
                continue
            self.repo.by_ids([directory["id"]])
            proof_ids.append(directory["id"])
            primary["confirmed_catalog_aliases"] = [{"source":alias["source"],
                "observation_id":alias["observation_id"], "document_id":alias["document_id"],
                "directory_observation_id":directory["id"]}]
            omit.add(alias["observation_id"])
        return [r for r in rows if r["observation_id"] not in omit]

    def publish_document(self, notice, data, pdf, fetched_at, parsed_at, *, attachment=None):
        row = notice["payload"]
        result = {**data, "code": row["code"], "date": row["date"],
                  "document_id": row["document_id"], "category": row["category"],
                  "catalog_observation_id": notice["id"], "pdf": pdf, "available_at": parsed_at}
        raw = {"provider": notice["provider"], "fetched_at": fetched_at,
               "dependencies": [notice["raw_ref"]], "disclosure_blob": pdf}
        historical = (data.get("financial_context") or {}).get("historical_only") or {}
        if historical.get("attestation_ref"):
            raw["dependencies"].append(historical["attestation_ref"])
        if attachment:
            result["attachment_source"] = attachment
            raw.update(provider=attachment["provider"], disclosure_attachment=attachment)
            if "match_ref" in attachment:
                raw["dependencies"].append(attachment["match_ref"])
                if aware_time(parsed_at) < aware_time(attachment["match_available_at"]):
                    raise ValueError("备用正文早于来源匹配证据")
        with self.repo.writer(), self.repo.connection(write=True) as connection:
            return self.repo.put("disclosure_document", [result], raw, key_fields=IDENTITY,
                                 connection=connection)[0]

    def query(self, *, start, end, code=None, market=None, cutoff=None, limit=100, complete=False):
        """Projection-only. No source reads beyond verified local objects."""
        start, end = session_date(start), session_date(end)
        days = (date.fromisoformat(end)-date.fromisoformat(start)).days
        if type(complete) is not bool or not 0 <= days <= (550 if code else 14) or type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("公告查询范围或条数越界")
        if (code is None) == (market is None) or (market is not None and market not in MARKETS):
            raise ValueError("必须且只能指定一个公告市场或证券")
        if code is not None:
            code = normalize_code(code)
        cutoff = aware_time(cutoff or timestamp()).isoformat()
        try:
            with self.repo.validation_scope():
                return self._query(start, end, code, market, cutoff, limit, complete=complete)
        except (CorruptData, OSError, KeyError, ValueError, sqlite3.Error) as exc:
            return DataResult("CORRUPT", None, ({"kind": "DISCLOSURE_SOURCE", "reason": str(exc)},))

    def _query(self, start, end, code, market, cutoff, limit, complete=False):
        exact = self.current_coverage(market, start, end, cutoff, verify=True) if market else None
        matched = set()
        coverage, gaps = [], []
        if exact:
            coverage.append(exact)
        elif market:
            day, last = date.fromisoformat(start), date.fromisoformat(end)
            while day <= last:
                token = day.isoformat()
                row = self.current_coverage(market, token, token, cutoff, verify=True)
                if row is None:
                    gaps.append(token)
                else:
                    coverage.append(row)
                day += timedelta(days=1)
        else:
            container = self._issuer_directory(code, start, end, cutoff)
            if container and self.issuer_current(container, cutoff, proofs=matched):
                coverage.extend(self.repo.by_ids([container["id"]]))
            else:
                matched.clear()
                coverage = self.incremental_coverage(code, start, end, cutoff)
                if not coverage:
                    gaps.append({"start": start, "end": end, "code": code})
        notices = self.repo.select("disclosure", code=code, start=start, end=end, cutoff=cutoff,
                                   verify=False)
        if market:
            # A superseded entry or a notice removed from a sealed directory must
            # not enter the new decision. Older fixture/aggregate proofs without
            # source_rows retain their original projection.
            members = {}
            for proof in coverage:
                payload = proof["payload"]
                if payload.get("source_rows") is not None and payload["start"] == payload["date"]:
                    members[payload["date"]] = set(payload["member_ids"])
            notices = [item for item in notices if item["code"].startswith(market)
                       and (item["session"] not in members or item["id"] in members[item["session"]])]
            missing_members = set().union(*members.values()) - {item["id"] for item in notices}
            if missing_members:
                restored = self.repo.by_ids(sorted(missing_members))
                if any(item["id"] not in members.get(item["session"], ())
                       or item["kind"] != "disclosure" or not item["code"].startswith(market)
                       or aware_time(item["available_at"]) > aware_time(cutoff) for item in restored):
                    raise ValueError("公告覆盖成员超出已核验范围")
                notices.extend(restored)
        supporting = []
        if code and coverage:
            notices, supporting = self.issuer_notices(notices, code, start, end, cutoff, coverage[0])
        notices, excluded = self.core_notices(notices)
        notices.sort(key=lambda item: (item["payload"]["published_at"], item["id"]), reverse=True)
        # Page immutable IDs inside one validation scope. Reconcile across pages only once.
        truncated = not complete and len(notices) > limit
        def resolve(ids):
            keys = list(dict.fromkeys(ids))
            rows = []
            for offset in range(0, len(keys), limit):
                batch = keys[offset:offset+limit]
                found = {r["id"]: r for r in self.repo.by_ids(batch)}
                if set(found) != set(batch):
                    raise ValueError("公告分段成员不完整")
                rows.extend(found[k] for k in batch)
            return rows
        notices = resolve(row["id"] for row in (notices if complete else notices[:limit]))
        doc_ids = {(item["code"], item["payload"]["document_id"]): item["id"]
                   for item in notices}
        candidates = [doc for doc in self.documents(code, start, end, cutoff=cutoff, verify=False)
                      if doc["payload"]["catalog_observation_id"] ==
                      doc_ids.get((doc["code"], doc["payload"]["document_id"]))]
        by_doc = {(doc["code"], doc["payload"]["document_id"]): doc
                  for doc in resolve(item["id"] for item in candidates)}
        rows, proof = [], [r["id"] for r in coverage] + excluded + supporting + sorted(matched)
        source_matches = {}
        for notice in notices:
            row = notice["payload"]
            source_matches.setdefault(digest(source_match_key(row)), set()).add(row["source"])
        for notice in notices:
            body = notice["payload"]
            doc = by_doc.get((notice["code"], body["document_id"]))
            proof.append(notice["id"])
            document = None
            if (doc and doc["payload"]["catalog_observation_id"] == notice["id"]
                    and self.attestation_current(doc, cutoff)):
                document = doc
                proof.append(doc["id"])
            if body.get("explicit_related"):
                tokens, invalid = related_tokens(body["explicit_related"])
                if not invalid:
                    body = {**body, "explicit_related": tokens}
            match_key = digest(source_match_key(body))
            rows.append({**body, **report_title_fields(notice, document), "available_at": notice["available_at"],
                         "source_fetched_at": notice["fetched_at"], "observation_id": notice["id"],
                         "possible_same_announcement": match_key if len(source_matches[match_key]) > 1
                         else None,
                         "document_state": document["payload"]["parse_state"] if document else "MISSING",
                         "document": document["payload"]
                         if document else None})
        if code:
            rows = self._canonical_attested_notices(rows, cutoff, proof)
            if not gaps and not truncated:
                from china_stock_sim.market.disclosure_multi_period import reconcile

                if coverage:
                    rows = self._historical_directory_rows(rows, cutoff, proof, coverage[0])
                rows = self._allocation_pairs(rows, cutoff, proof, coverage)
                reconcile(rows, coverage)
        issues = [{"kind": "COVERAGE_GAP", "scope": item} for item in gaps]
        issues.extend(_ambiguous_originals(rows))
        if truncated:
            issues.append({"kind": "RESULT_LIMIT", "limit": limit})
        return DataResult("PARTIAL" if rows and issues else "WAITING_DATA" if issues else "READY",
                          {"notices": rows, "coverage": [dict(r["payload"], available_at=r["available_at"],
                            observation_id=r["id"]) for r in coverage],
                           "known_at": cutoff, "scope": "CORE_DISCLOSURES_ONLY",
                           "coverage_applies_to": "DIRECTORY_ONLY"},
                          tuple(issues), tuple(dict.fromkeys(proof)))
