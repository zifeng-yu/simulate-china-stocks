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
    title = re.sub(r"[\s:：]", "", row["title"])
    return [row["code"], row["date"], row["category"], title]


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

    def current_coverage(self, code, start, end, cutoff, *, verify=False):
        row = self.coverage(code, start, end, cutoff, verify=verify)
        if row and row["payload"].get("complete") is True:
            fetched = aware_time(row["fetched_at"]).astimezone(SHANGHAI).date()
            observed = aware_time(cutoff).astimezone(SHANGHAI).date()
            if fetched > date.fromisoformat(end) or fetched == observed == date.fromisoformat(end):
                return row
        return None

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

    def query(self, *, start, end, code=None, market=None, cutoff=None, limit=100):
        """Projection-only. No source reads beyond verified local objects."""
        start, end = session_date(start), session_date(end)
        days = (date.fromisoformat(end)-date.fromisoformat(start)).days
        if not 0 <= days <= (550 if code else 14) or type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("公告查询范围或条数越界")
        if (code is None) == (market is None) or (market is not None and market not in MARKETS):
            raise ValueError("必须且只能指定一个公告市场或证券")
        if code is not None:
            code = normalize_code(code)
        cutoff = aware_time(cutoff or timestamp()).isoformat()
        try:
            with self.repo.validation_scope():
                return self._query(start, end, code, market, cutoff, limit)
        except (CorruptData, OSError, KeyError, ValueError, sqlite3.Error) as exc:
            return DataResult("CORRUPT", None, ({"kind": "DISCLOSURE_SOURCE", "reason": str(exc)},))

    def _query(self, start, end, code, market, cutoff, limit):
        exact = (self.current_coverage(market, start, end, cutoff, verify=True) if market
                 else self.coverage(code, start, end, cutoff))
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
            wider = self.repo.select("disclosure_coverage", code=code, start=end, cutoff=cutoff,
                                     verify=False)
            container = next((row for row in wider if row["payload"]["start"] <= start), None)
            if container:
                coverage.extend(self.repo.by_ids([container["id"]]))
            else:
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
        notices, excluded = self.core_notices(notices)
        notices.sort(key=lambda item: (item["payload"]["published_at"], item["id"]), reverse=True)
        truncated = len(notices) > limit
        notices = self.repo.by_ids([row["id"] for row in notices[:limit]])
        doc_ids = {(item["code"], item["payload"]["document_id"]): item["id"]
                   for item in notices}
        candidates = [doc for doc in self.documents(code, start, end, cutoff=cutoff, verify=False)
                      if doc["payload"]["catalog_observation_id"] ==
                      doc_ids.get((doc["code"], doc["payload"]["document_id"]))]
        by_doc = {(doc["code"], doc["payload"]["document_id"]): doc
                  for doc in self.repo.by_ids([item["id"] for item in candidates])}
        rows, proof = [], [r["id"] for r in coverage] + excluded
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
