"""Restartable disclosure collection shared by explicit commands and strategy four."""

import fcntl
import json
import re
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from importlib.util import find_spec
from pathlib import Path
from zoneinfo import ZoneInfo

from china_stock_sim.common.evidence_objects import iter_bytes, put_blob
from china_stock_sim.config import local_path
from china_stock_sim.market.contracts import DataRequest, aware_time, session_date
from china_stock_sim.market.disclosure_catalog import (
    MARKETS,
    normal_page,
    page_params,
    same_membership,
    saved_page,
)
from china_stock_sim.market.disclosure_diagnostics import required_evidence
from china_stock_sim.market.disclosure_multi_period import OPINION_RULE, opinion_current
from china_stock_sim.market.disclosure_restatement import SCAN_RULE
from china_stock_sim.market.disclosure_store import (
    DisclosureStore,
    related_tokens,
    report_title_fields,
    source_match_key,
)
from china_stock_sim.market.disclosure_text import (
    EXTRACTOR_VERSION,
    extract,
    pdf_pages,
    quarter_report_period,
    report_period,
    scan_pages,
)
from china_stock_sim.market.providers.disclosures import PDF_BYTES, attachment, request
from china_stock_sim.market.providers.http import HTTPProviderError
from china_stock_sim.market.repository import timestamp
from china_stock_sim.market.service import MarketDataService
from china_stock_sim.market.storage import digest, read_json, write_json
from china_stock_sim.runtime.evening_timing import measured_call
from china_stock_sim.runtime.net_time import idle_wait
from china_stock_sim.runtime.recording import emit_event

ZONE = ZoneInfo("Asia/Shanghai")
MIB = 1024 * 1024
DISCOVERY_TYPES = {"FORECAST", "EXPRESS", "REPORT", "CORRECTION"}
DIRECTORY_TIMEOUT = 8
DECISION_SECONDS = 30
# Leave setup time before the first network dispatch.
DIRECTORY_MIN_SECONDS = DECISION_SECONDS + DIRECTORY_TIMEOUT + 2
AFTER_MIDNIGHT_SECONDS = 120
AFTER_MIDNIGHT_DIRECTORY_REQUESTS = 8


INITIAL_LIMITS = {"seconds": 600, "directories": 128, "pdf_count": 40,
                  "pdf_bytes": 40 * MIB, "market_requests": 32}


# Bump independently of PDF extraction: a new pairing rule needs a new
# decision over existing evidence, not a fresh network allowance.
PAIRING_RULE = "allocation-linked-groups-3"


def _review_current(payload):
    return opinion_current(payload) and not (
        (payload.get("ocr_review") or payload.get("scan_identifiers") or "mixed_report" in payload)
        and payload.get("scan_rule") != SCAN_RULE)


def _bind_scan_attempts(staged):
    # This is a per-original OCR retry cap, never a target download/time grant.
    if staged.get("attempt_rule") != SCAN_RULE:
        staged.pop("ocr_failures", None)
        staged["attempt_rule"] = SCAN_RULE


def target_limit(state, resource):
    return max(INITIAL_LIMITS[resource], state.get("granted_limits", {}).get(resource, 0))


def target_exhausted(state):
    if state["seconds"] + 31 > target_limit(state, "seconds"):
        return True
    if state.get("quota_contract") == "TARGET_RESOURCES":
        return False
    return state["batches"] >= 2


def resource_balance(state):
    names = {"directories": "remaining_directory_requests", "seconds": "remaining_seconds",
             "pdf_count": "remaining_pdf_requests", "pdf_bytes": "remaining_pdf_bytes",
             "market_requests": "remaining_market_requests"}
    return {name: max(0, int(target_limit(state, resource) - state.get(resource, 0)))
            for resource, name in names.items()}


def _directory_sources(code):
    # _try_window uses CNINFO first. SZSE can serve a market directory but not an issuer query.
    if len(code) == 2 or code.startswith("SH"):
        return ("cninfo", MARKETS[code[:2]][0])
    return ("cninfo",)


def _waits_for_directory_reserve(issue):
    return "WAIT_FOR_MIDNIGHT_WINDOWS" in (issue.get("reason"), issue.get("primary"), issue.get("fallback"))


def document_needs_review(row, parsed):
    profit = parsed["fields"].get("net_profit", {})
    context = parsed.get("financial_context") or {}
    restatement = context.get("historical_only") or {}
    if (row["category"] == "CORRECTION" and restatement.get("attestation_ref")
            and context.get("issuer_security_code") == row["code"][2:]):
        return False
    if (context.get("document_role") == "CORRECTION_NOTICE" and context.get("names_revised_report")
            and context.get("original_publication_date") and context.get("issuer_security_code") == row["code"][2:]):
        return False  # This notice names a separately verified report; the strategy binds its financial facts.
    return parsed["parse_state"] == "NO_TEXT" or (
        row["category"] in DISCOVERY_TYPES
        and not (parsed["period_end"] and profit and profit.get("basis") != "UNCONFIRMED"))


class Paused(Exception):
    """Clean budget/deadline/cooldown yield; partial state remains resumable."""


@contextmanager
def collector_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Paused("DISCLOSURE_BUSY") from exc
        yield


def state_value(path, initial):
    if not path.exists():
        return initial
    if path.stat().st_size > 2_000_000:
        raise ValueError("公告恢复状态超过大小限制")
    envelope = read_json(path)
    if set(envelope) != {"data", "sha256"} or digest(envelope["data"]) != envelope["sha256"]:
        raise ValueError("公告恢复状态损坏")
    return envelope["data"]


def save_state(path, state):
    write_json(path, {"data": state, "sha256": digest(state)})


class DisclosureCollector:
    def __init__(self, root, *, transport=request, parser=pdf_pages, clock=None,
                 monotonic=time.monotonic, sleeper=time.sleep):
        self.root = Path(root).resolve()
        self.store = DisclosureStore(self.root)
        self.repo = self.store.repo
        self.market = MarketDataService(self.root)
        self.state_dir = local_path(self.root, "data/state/disclosures")
        self.transport, self.parser = transport, parser
        self.clock = clock or (lambda: aware_time(timestamp()))
        self.monotonic, self.sleeper = monotonic, sleeper
        self.last_request = {}

    def _reset_run(self):
        self.issues = []
        self.source_status = {}
        self.issuer_map = None
        self.earlier_start = None
        self.earlier_result = None
        self.completed = {}
        self.midnight_reserve = 0
        self.reused_windows = set()
        self.touched = set()
        self.document_proofs = {}
        self._scan_cache = {}

    def now(self):
        return aware_time(self.clock()).astimezone(ZONE)

    def remaining(self, *, reserve=DECISION_SECONDS):
        return min(self.deadline-self.monotonic(),
                   (self.cutoff-self.now()).total_seconds()) - reserve

    def _save(self):
        save_state(self.target_path, self.state)

    def _pending_issuer_windows(self, previous, start, end, holding_start, priority, open_entries):
        # Only the scopes actually opened by _run and _issuer_and_candidate qualify.
        history = (date.fromisoformat(start) - timedelta(days=500)).isoformat()
        allowed = {(code, history if code in open_entries else holding_start, end) for code in priority}
        allowed.update((code, history, end) for code in self.state.get("candidates", {}))
        pending = set()
        for issue in previous.get("issues", []):
            scope = issue.get("scope")
            if (issue.get("kind") == "COVERAGE_GAP" and isinstance(scope, (list, tuple))
                    and len(scope) == 3 and all(isinstance(item, str) for item in scope)
                    and tuple(scope) in allowed):
                pending.add(tuple(scope))
        return sorted(scope for scope in pending if not self.store.current_coverage(*scope, self.now()))

    def _fund_directory_slice(self, unit, required, legacy_required, reserve, now, *, preview=False):
        protected = AFTER_MIDNIGHT_DIRECTORY_REQUESTS if reserve else 0
        limit = target_limit(self.state, "directories")
        required_limit = self.state["directories"] + protected + required
        if limit >= required_limit:
            return preview
        grants = self.state.get("work_grants", {}).get("directories", {})
        receipt = {"before": limit, "after": required_limit, "requests_required": required,
                   "at": now.isoformat()}
        if unit in grants:
            prior = grants[unit]
            # Preserve the original receipt. Only the old formula demonstrably
            # funding too few requests can earn a single complete restart.
            if not (isinstance(prior, dict) and set(prior) == {"before", "after", "at"}
                    and type(prior["before"]) is int and type(prior["after"]) is int
                    and 0 <= prior["before"] < prior["after"] <= limit
                    and legacy_required <= prior["after"] - prior["before"] < required):
                return False
        if preview:
            return True
        if unit in grants:
            grants[unit]["resume_correction"] = receipt
        else:
            self.state["work_grants"].setdefault("directories", {})[unit] = receipt
        self.state["granted_limits"]["directories"] = required_limit
        return True

    def _grant_work(self, missing, previous, end, budget, *, prewarm=False, issuer_windows=(),
                    resource_wait=False, directory_preview=False):
        """Allocate one recoverable slice for demonstrated work, under collector_lock."""
        if not missing and not previous.get("issues"):
            return
        now = self.now()
        wall = (self.cutoff - now).total_seconds()
        if min(budget, wall) <= 31:
            return
        limits = self.state.get("granted_limits", {})
        grants = self.state.get("work_grants", {})
        scopes = [(gap["market"], gap["date"], gap["date"]) for gap in missing]
        scopes.extend(issuer_windows)
        cooldowns = state_value(self.state_dir / "cooldowns.json", {})
        routes = {}
        for code, first, last in scopes:
            usable = [src for src in _directory_sources(code) if cooldowns.get(src, "") <= now.isoformat()]
            if usable:
                routes[(code, first, last)] = usable
        eligible = [(code, first) for code, first, _ in routes if len(code) == 2]
        parts = state_value(self.state_dir / "partitions.json", {})
        previous_pages = {(tuple(v["scope"]), v.get("source")): v for v in previous.get("pages", []) if v.get("scope")}
        for part in parts.values():
            if isinstance(part, dict) and part.get("scope") and part.get("refs"):
                previous_pages[tuple(part["scope"]), part.get("source")] = {
                    "processed": len(part["refs"]), "expected": part.get("expected_pages")}
        # An increasing, persistent high-water mark avoids granting for alternating pages.
        water = self.state.get("window_high_water", {}).copy()
        if not directory_preview:
            self.state["window_high_water"] = water
            self.state["granted_limits"] = limits
            self.state["work_grants"] = grants
        needed = 0
        old_needed = 0
        for scope, sources in routes.items():
            code, first, last = scope
            route_requests = 3  # Unseen source: allow a small discovery slice.
            old_estimates = []
            for source in sources:
                page = previous_pages.get((scope, source), {})
                processed = page.get("processed") or 0
                # Preserve market-window grant keys from before issuer support.
                window = (code, first) if len(code) == 2 else scope
                location = ":".join((*window, source))
                water[location] = max(water.get(location, 0), processed)
                expected = page.get("expected")
                if type(expected) is int and expected >= 1:
                    # _window always requests the first page, including on resume.
                    # A multi-page seal then re-reads both ends, a single-page seal just one.
                    unseen = max(0, expected - max(1, processed))
                    boundaries = 1 if expected == 1 else 2
                    if source == sources[0]:
                        route_requests = 1 + unseen + boundaries
                    old_estimates.append(max(2, expected - processed + 2))
            needed += route_requests
            old_needed += min(old_estimates, default=3)
        kinds = {v.get("kind") for v in previous.get("issues", [])}
        documents = any(k in {"DOCUMENT_PENDING", "CANDIDATE_DATA_PENDING"} for k in kinds)
        market_pending = bool(kinds & {"CANDIDATE_BAR_PENDING", "MARKET_INPUT_NOT_COMPLETE", "MARKET_GAPS", "MARKET_DATA_PENDING"})
        if not routes and not documents and not market_pending:
            return
        # Only a real provider backoff expiry creates a recovery opportunity.
        recovered = {k:v for k,v in cooldowns.items() if v <= now.isoformat()}
        unit_inputs = [end, sorted(eligible), sorted(water.items()), recovered,
                       sorted(self.state.get("completed", {})), len(self.state.get("attachments", {})),
                       len(self.state.get("candidates", {})), sorted(k for k in kinds if k)]
        issuers = sorted(scope for scope in routes if len(scope[0]) > 2)
        # Bind refresh funding to the expired proof, never to scheduler ticks.
        expired = []
        for code, day in eligible:
            prior = self.store.coverage(code, day, day, now, verify=False)
            if prior and not self.store.current_coverage(code, day, day, now):
                expired.append(prior["id"])
        if expired:
            unit_inputs.append(sorted(expired))
        if issuers:
            unit_inputs.append(issuers)
            # A batch may have to resolve the issuer before its first catalog call.
            # CNINFO's mapping is shared across both exchanges for the whole batch.
            if any("cninfo" in routes[scope] for scope in issuers):
                needed += 1
        fallback_routes = sorted(scope for scope, sources in routes.items() if sources[0] != "cninfo")
        if fallback_routes:
            unit_inputs.append(["exchange_fallback", fallback_routes])
        if "CANDIDATE_BAR_PENDING" in kinds:
            unit_inputs.append(sorted(tuple(i["scope"]) for i in previous.get("issues", ())
                                      if i.get("kind") == "CANDIDATE_BAR_PENDING" and i.get("scope")))
        unit = digest(unit_inputs)
        reserve = AFTER_MIDNIGHT_SECONDS if self.state.get("target", end) > end else 0
        if directory_preview:
            # Decide whether a new slice can dispatch, without persisting an allowance.
            # The next caller must still check its own deadline, acquire the lock and grant it.
            active_room = target_limit(self.state, "seconds") - self.state["seconds"] - reserve
            if not needed or (active_room < DIRECTORY_MIN_SECONDS and unit in grants.get("seconds", {})):
                return False
            return self._fund_directory_slice(unit, min(64, needed), min(64, old_needed), reserve, now,
                                              preview=True)
        # A positive balance after the decision reserve may still be too
        # short to dispatch even one directory request. Fund once per proof.
        minimum_seconds = DIRECTORY_MIN_SECONDS if needed else 31
        required = {"seconds": (min(budget, int(wall), 120), reserve + minimum_seconds)}
        if documents:
            # A new transfer may need the full file allowance. Never grow grants
            # on a timer alone once all eligible attachments are terminal.
            # One slot per distinct pending body, plus one possible mirror per
            # exchange body. Bound each grant by dispatch time and candidate capacity.
            work = {tuple(i.get("scope") or ()): i.get("kind") for i in previous.get("issues", ())
                    if i.get("kind") in {"DOCUMENT_PENDING", "CANDIDATE_DATA_PENDING"}}
            slots = room = 0
            capacity = max(1, min(8, int((min(budget, wall) - DECISION_SECONDS) // 12)))
            for scope, kind in sorted(work.items())[:capacity]:
                exchange = kind == "DOCUMENT_PENDING" and any(
                    str(token).startswith(("sse:", "szse:")) for token in scope)
                slots += 2 if exchange else 1
                room += 20 * MIB if exchange else PDF_BYTES
            required.update(pdf_count=(slots, slots), pdf_bytes=(room, room))
            required["seconds"] = (min(budget, int(wall)), reserve + min(budget, 200))
            pdf_unit = digest([end, "pdf-stream", EXTRACTOR_VERSION,
                           sorted(tuple(i.get("scope", ())) for i in previous.get("issues", [])
                                  if i["kind"] in {"DOCUMENT_PENDING", "CANDIDATE_DATA_PENDING"}),
                           sorted(self.state.get("pdf_cache", {})),
                           sorted((k, v["attempts"]) for k, v in self.state.get("pdf_failures", {}).items())])
        if market_pending:
            missing_codes = {i["scope"][0] for i in previous.get("issues", ())
                             if i.get("kind") == "CANDIDATE_BAR_PENDING" and i.get("scope")}
            allowance = max(1, min(32, 4 * len(missing_codes)))
            required["market_requests"] = (allowance, allowance)
        if prewarm:
            required["batches"] = (1,1)
        changed = False
        resume_funded = False
        if needed:
            size = min(64, needed)
            changed = self._fund_directory_slice(unit, size, min(64, old_needed), reserve, now)
            if resource_wait and not changed:
                # A crash can leave a committed grant next to the prior round's
                # midnight wait. Reuse its unspent capacity without issuing it twice.
                prior = grants.get("directories", {}).get(unit, {})
                receipt = prior.get("resume_correction", prior) if isinstance(prior, dict) else {}
                protected = AFTER_MIDNIGHT_DIRECTORY_REQUESTS if reserve else 0
                available = target_limit(self.state, "directories") - self.state["directories"] - protected
                resume_funded = receipt.get("requests_required") == size and available >= size
        for name, (amount, minimum) in required.items():
            resource_unit = pdf_unit if documents and name in {"seconds", "pdf_bytes", "pdf_count"} else unit
            limit = limits.get("batches", 2) if name == "batches" else target_limit(self.state, name)
            used = self.state.get(name, 0)
            if limit-used >= minimum:
                continue
            applied = grants.setdefault(name, {})
            if resource_unit in applied:
                continue
            preserved = 0
            if name == "seconds":
                preserved = reserve
            if name in {"pdf_bytes", "pdf_count"}:
                limits[name] = used + amount
            elif name == "seconds" and documents:
                limits[name] = max(limit, used + preserved + amount)
            else:
                limits[name] = max(limit, used + preserved) + amount
            applied[resource_unit] = {"before":limit, "after":limits[name], "at":now.isoformat()}
            changed = True
        if changed:
            self._save()
            emit_event("disclosure.grant", target_session=self.state.get("target"), progress_key=unit,
                       reason="VERIFIED_OUTSTANDING_WORK", **resource_balance(self.state))
        return changed or resume_funded

    def _start_batch(self, budget, *, keep_from, keep_scopes=(), monotonic_deadline=None):
        started = self.monotonic()
        reserve = min(budget, target_limit(self.state, "seconds")-self.state["seconds"])
        if monotonic_deadline is not None:
            reserve = min(reserve, monotonic_deadline-started)
        self.deadline = started+reserve
        if self.remaining() <= 0:
            raise Paused("DECISION_RESERVE")
        self.state["batches"] += 1
        self.state["seconds"] += reserve
        self.state["status"] = "IN_PROGRESS"
        self._save()
        emit_event("disclosure.batch", target_session=self.state.get("target"), event_version=1,
                   batch_number=self.state["batches"], status="STARTED", grant_ms=int(reserve*1000),
                   observed_at=self.now().isoformat(), **resource_balance(self.state))
        self.round = {"directories": 0, "pdf_count": 0, "pdf_bytes": 0,
                      "directory_received_bytes": 0, "pdf_received_bytes": 0}
        self.directory_started = None
        self.progress_path = self.state_dir/"partitions.json"
        saved = state_value(self.progress_path, {})
        # Resumed pages still have to pass a fresh boundary check before publishing.
        self.progress = {key: value for key, value in saved.items() if (value["refs"] or value.get("regrab"))
                         and (value["scope"][2] >= keep_from or tuple(value["scope"]) in keep_scopes)}
        save_state(self.progress_path, self.progress)
        return started, reserve

    def _finish_batch(self, started, reserve):
        elapsed = max(0, self.monotonic()-started)
        self.state["seconds"] += min(reserve, elapsed)-reserve
        return {**self.round, "seconds": round(elapsed, 3)}

    def _load_cooldown(self):
        self.cooldown = state_value(self.state_dir/"cooldowns.json", {})
        stamp = self.now().isoformat()
        if all(self.cooldown.get(src, "") > stamp for src in ("cninfo", "sse", "szse")):
            raise Paused("SOURCE_COOLDOWN")

    def _use_coverage(self, scope, existing):
        self.repo.by_ids([existing["id"]])
        self.completed[scope] = existing["id"]
        self.reused_windows.add(scope)

    def _request(self, kind, params, *, cap=None, scope=None, page=None, purpose=None):
        remaining = self.remaining()
        if remaining <= 0:
            raise Paused("DECISION_RESERVE")
        default = 12 if kind == "pdf" else DIRECTORY_TIMEOUT
        if kind != "pdf":
            if self.round["directories"] >= 64 or self.state["directories"] >= target_limit(self.state, "directories"):
                raise Paused("DIRECTORY_LIMIT")
            if self.directory_started is None:
                self.directory_started = self.monotonic()
            remaining = min(remaining, 180-(self.monotonic()-self.directory_started))
            if remaining <= 0:
                raise Paused("DIRECTORY_TIME")
        if (kind != "pdf" and getattr(self, "midnight_reserve", 0)
                and self.state["directories"] >= target_limit(self.state, "directories") - self.midnight_reserve):
            raise Paused("WAIT_FOR_MIDNIGHT_WINDOWS")
        source = params["source"] if kind == "pdf" else ("cninfo" if kind == "issuers" else kind)
        if self.cooldown.get(source, "") > self.now().isoformat():
            raise Paused("SOURCE_COOLDOWN")
        wait = 0.18-(self.monotonic()-self.last_request.get(source, -10**10))
        if wait > 0:
            if wait >= remaining:
                raise Paused("DECISION_RESERVE")
            with idle_wait():
                self.sleeper(wait)
            remaining -= wait
        if remaining < default:
            raise Paused("SLICE_TOO_SHORT")
        if kind == "pdf":
            allowance = min(PDF_BYTES, cap or PDF_BYTES, 20*MIB-self.round["pdf_bytes"],
                            target_limit(self.state, "pdf_bytes")-self.state["pdf_bytes"])
            if allowance <= 0 or self.round["pdf_count"] >= 20 or self.state["pdf_count"] >= target_limit(self.state, "pdf_count"):
                raise Paused("PDF_LIMIT")
            self._last_pdf_limit = allowance
            self.round["pdf_count"] += 1
            self.state["pdf_count"] += 1
            # Reserve before dispatch. Killed jobs never reclaim unobserved usage.
            self.round["pdf_bytes"] += allowance
            self.state["pdf_bytes"] += allowance
        else:
            self.round["directories"] += 1
            self.state["directories"] += 1
            allowance = None
            attempt = {"number": self.state["directories"], "source": source,
                       "scope": list(scope or (params.get("market"),)), "page": page,
                       "purpose": purpose or kind, "at": self.now().isoformat(),
                       "remaining": target_limit(self.state, "directories") - self.state["directories"], "result": "DISPATCHED"}
            self.state.setdefault("directory_attempts", []).append(attempt)
            if self.state["directories"] == target_limit(self.state, "directories"):
                self.state["directory_exhausted_at"] = attempt["at"]
        self._save()
        self.last_request[source] = self.monotonic()
        try:
            timeout = min(remaining, 150 if kind == "pdf" else default)
            raw, fetched, url = measured_call("source", self.transport, kind, params, timeout,
                                               max_bytes=allowance)
        except HTTPProviderError as exc:
            reason = getattr(exc, "transport_reason", None)
            phase = getattr(exc, "transport_phase", None)
            if not reason:
                reason = "HTTP_" + str(exc.status_code) if type(exc.status_code) is int else "SOURCE_REJECTED"
            diagnostic = {"reason": reason, "operation": phase or "TRANSPORT"}
            emit_event("disclosure.transport_failure", source=source, category=kind, **diagnostic)
            if kind != "pdf":
                attempt.update(result="SOURCE_ERROR", **diagnostic)
                self._save()
            observed = getattr(exc, "body_bytes", None)
            if kind == "pdf" and observed is None and phase == "OPEN":
                # No response body has been opened. A worker killed mid-read
                # without a byte count must still retain its full reservation.
                observed = 0
            if kind == "pdf" and type(observed) is int and 0 <= observed <= allowance + 1:
                refund = max(0, allowance - observed)
                self.round["pdf_bytes"] -= refund
                self.round["pdf_received_bytes"] += observed
                self.state["pdf_bytes"] -= refund
                self._save()
            elif kind == "pdf":
                self.round["pdf_unobserved_reserved"] = self.round.get("pdf_unobserved_reserved", 0) + allowance
            self.source_status[source] = "SOURCE_TIMEOUT_OR_UNAVAILABLE" if exc.retryable else "SOURCE_REJECTED"
            if exc.retryable:
                delay = max(1, exc.retry_after_seconds or 60)
                self.cooldown[source] = (self.now()+timedelta(seconds=delay)).isoformat()
                save_state(self.state_dir/"cooldowns.json", self.cooldown)
            raise
        except (ValueError, OSError, TimeoutError):
            self.source_status[source] = "SOURCE_UNAVAILABLE"
            if kind != "pdf":
                attempt["result"] = "SOURCE_ERROR"
                self._save()
            raise
        self.source_status[source] = "RECEIVED"
        if kind == "pdf":
            self.round["pdf_bytes"] -= allowance-len(raw)
            self.round["pdf_received_bytes"] += len(raw)
            self.state["pdf_bytes"] -= allowance-len(raw)
            self._save()
        else:
            self.round["directory_received_bytes"] += len(raw)
            attempt["result"] = "RECEIVED"
            self._save()
        return raw, fetched, url

    def _issuer(self, code):
        market, symbol = code[:2], code[2:]
        if self.issuer_map is None:
            raw, _, _ = self._request("issuers", {"market": market})
            data = json.loads(raw)
            if not isinstance(data, dict) or not isinstance(data.get("stockList"), list):
                raise ValueError("巨潮证券映射结构无法核验")
            self.issuer_map = {str(r["code"]): r["orgId"] for r in data["stockList"]
                               if isinstance(r, dict) and isinstance(r.get("orgId"), str)
                               and "code" in r}
        org = self.issuer_map.get(symbol)
        if not org or not re.fullmatch(r"[A-Za-z0-9_-]{2,80}", org):
            raise ValueError("无已核巨潮发行人映射")
        return f"{symbol},{org}"

    def _page(self, source, scope, page, issuer, purpose="NEW_PAGE"):
        code, start, end = scope
        params = page_params(source, code[:2], start, end, page, issuer=issuer)
        raw, fetched, url = self._request(source, params, scope=scope, page=page, purpose=purpose)
        attempt = self.state["directory_attempts"][-1]
        try:
            result = normal_page(json.loads(raw), source, code[:2], start, end, page,
                                 code=code if len(code) > 2 else None)
        except (KeyError, TypeError, ValueError):
            attempt["result"] = "INVALID_PAGE"
            self._save()
            raise
        record = {"provider": source, "fetched_at": fetched, "url": url, "params": params,
                  "raw_text": raw.decode("utf-8"), "page_signature": result["signature"]}
        ref = self.repo.save_raw(record)
        attempt.update(result="PAGE_SAVED", raw_ref=ref)
        self._save()
        return result, ref, fetched

    def _read_page(self, source, scope, page, ref):
        return saved_page(self.repo.read_validated_raw(ref), source, *scope, page)

    def _window(self, scope, source, issuer=None):
        code, start, end = scope
        ident = digest([scope, source])
        existing = self.store.current_coverage(code, start, end, self.now())
        if existing:
            self._use_coverage(scope, existing)
            return
        partition = self.progress.setdefault(ident, {"scope": list(scope), "refs": []})
        paths = partition["refs"]
        first, first_ref, fetched = self._page(source, scope, 1, issuer,
            "RESUME_BOUNDARY" if paths else "REGRAB" if partition.get("regrab") else "NEW_PAGE")
        partition.update(source=source, expected_pages=first["page_count"])
        checks = []
        pages = [first]
        if paths:
            try:
                cached = self._read_page(source, scope, 1, paths[0])
            except (KeyError, OSError, TypeError, ValueError):
                cached = None
            if not cached or not same_membership(cached, first, source, self.now(), self.cutoff):
                paths.clear()
                partition["regrab"] = True
            else:
                if cached["signature"] != first["signature"]:
                    checks.append(paths[0])
                    paths[0] = first_ref
                checks.append(first_ref)
        if not paths:
            paths.append(first_ref)
        save_state(self.progress_path, self.progress)
        for index in range(2, first["page_count"]+1):
            if index <= len(paths):
                try:
                    page = self._read_page(source, scope, index, paths[index-1])
                except (OSError, KeyError, TypeError, ValueError):
                    del paths[index-1:]
                    save_state(self.progress_path, self.progress)
                    raise
            else:
                page, ref, fetched = self._page(source, scope, index, issuer,
                                                "REGRAB" if partition.get("regrab") else "NEW_PAGE")
                paths.append(ref)
                save_state(self.progress_path, self.progress)
            if page["total"] != first["total"]:
                paths.clear()
                partition["regrab"] = True
                save_state(self.progress_path, self.progress)
                raise ValueError("窗口分页总量已变化")
            pages.append(page)
        identity = [key for page in pages for key in page["identity_keys"]]
        if len(identity) != first["total"] or len(set(identity)) != len(identity):
            paths.clear()
            partition["regrab"] = True
            save_state(self.progress_path, self.progress)
            raise ValueError("窗口存在重复或缺失的公告身份")
        boundaries = {}
        for index in dict.fromkeys((len(pages), 1)):
            checked, ref, fetched = self._page(source, scope, index, issuer, "SEAL_BOUNDARY")
            previous = pages[index-1]
            if not same_membership(previous, checked, source, self.now(), self.cutoff):
                paths.clear()
                partition["regrab"] = True
                save_state(self.progress_path, self.progress)
                raise ValueError("公告分页头尾在采集期间变化")
            if previous["signature"] != checked["signature"]:
                checks.append(paths[index-1])
                paths[index-1], pages[index-1] = ref, checked
                save_state(self.progress_path, self.progress)
                # Obtain independent evidence that the corrected boundary is stable.
                again, confirm, fetched = self._page(source, scope, index, issuer, "REVISED_BOUNDARY")
                if again["total"] != checked["total"] or again["signature"] != checked["signature"]:
                    paths.clear()
                    save_state(self.progress_path, self.progress)
                    raise ValueError("公告更正边界仍在变化")
                checks.append(confirm)
                boundaries[index] = (confirm, again["signature"])
            else:
                boundaries[index] = (ref, checked["signature"])
            checks.append(ref)
        proof = self.store.publish_catalog(code, start, end, paths[:len(pages)], pages,
                                           checks, source=source, fetched_at=fetched, boundaries=boundaries,
                                           available_at=max(self.now(), aware_time(fetched)).isoformat())
        self.completed[scope] = proof
        self.state["completed"][ident] = proof
        self._save()
        del self.progress[ident]
        save_state(self.progress_path, self.progress)

    def _try_window(self, scope, org=None):
        code, start, end = scope
        key = (code, start, end)
        if key in self.completed:
            return
        try:
            if len(code) > 2 and not org:
                # Apply the same freshness check as _window before requesting a mapping.
                existing = self.store.current_coverage(code, start, end, self.now())
                if existing:
                    self._use_coverage(key, existing)
                    return
                org = self._issuer(code)
            self._window(key, "cninfo", org)
        except (HTTPProviderError, OSError, ValueError, KeyError, TypeError, OverflowError, Paused) as exc:
            retry_fallback = not isinstance(exc, Paused) or str(exc) == "SOURCE_COOLDOWN"
            if retry_fallback and (len(code) == 2 or code.startswith("SH")):
                try:
                    self._window(key, "sse" if code.startswith("SH") else "szse",
                                 code[2:] if len(code) > 2 else None)
                    return
                except (HTTPProviderError, OSError, ValueError, KeyError, TypeError, OverflowError,
                        Paused, RuntimeError) as fallback:
                    self.issues.append({"scope": list(scope), "kind": "COVERAGE_GAP",
                                        "primary": str(exc), "fallback": str(fallback)})
                    return
            self.issues.append({"scope": list(scope), "kind": "COVERAGE_GAP", "reason": str(exc)})
        except RuntimeError as exc:
            self.issues.append({"scope": list(scope), "kind": "MARKET_WRITER_BUSY",
                                "reason": str(exc)})

    def _notices(self, start, end, code=None):
        notices = self.repo.select("disclosure", code=code, start=start, end=end,
                                   cutoff=self.now(), verify=False)
        if code is None:
            # Use the same sealed market members as the planning projection.
            members = {}
            for venue in MARKETS:
                for proof in self.repo.select("disclosure_coverage", code=venue, start=start,
                                              end=end, cutoff=self.now(), verify=False):
                    payload = proof["payload"]
                    if payload["start"] == proof["session"] and "source_rows" in payload:
                        members[venue, proof["session"]] = set(payload["member_ids"])
            notices = [v for v in notices if (v["code"][:2], v["session"]) not in members]
            ids = set().union(*members.values())
            if ids:
                notices.extend(self.repo.by_ids(sorted(ids)))
        else:
            notices, _ = self.store.issuer_notices(notices, code, start, end, self.now())
        core, _ = self.store.core_notices(notices)
        return sorted(core, key=lambda row: (row["payload"]["published_at"], row["code"],
                                             row["payload"]["document_id"]), reverse=True)

    def _mirror_route(self, row):
        code, day = row["code"], row["date"]
        proof = self.store.coverage(code, day, day, self.now(), verify=False)
        if not proof or proof["provider"] != "cninfo":
            proof = self.store.coverage(code[:2], day, day, self.now(), verify=False)
        if proof and proof["provider"] == "cninfo":
            self.repo.by_ids([proof["id"]])
            members = set(proof["payload"]["member_ids"])
            rows = [item["payload"] for item in self._notices(day, day, code)
                    if item["id"] in members and item["provider"] == "cninfo"]
            reference, checked_at = proof["raw_ref"], proof["available_at"]
        else:
            page, reference, checked_at = self._page("cninfo", (code, day, day), 1, self._issuer(code))
            if page["page_count"] != 1:
                raise ValueError("备用正文的巨潮定向目录超出单页，无法确认唯一性")
            rows = page["rows"]
        matches = [candidate for candidate in rows
                   if source_match_key(candidate) == source_match_key(row)]
        if len(matches) != 1 or not matches[0]["attachment_path"]:
            raise ValueError("备用正文无法唯一核对同证券、日期、标题及类别")
        match = matches[0]
        return {"provider": "cninfo", "path": match["attachment_path"],
                "document_id": match["document_id"], "match_ref": reference,
                "match_available_at": checked_at}

    def _cached_blob(self, route):
        key = digest([route["provider"], route["path"], route["document_id"]])
        return self.state["pdf_cache"][key]["blob"]

    def _route_pdf(self, route):
        provider, path = route["provider"], route["path"]
        url = attachment(provider, path)
        key = digest([provider, path, route["document_id"]])
        cache = self.state.setdefault("pdf_cache", {})
        failures = self.state.setdefault("pdf_failures", {})
        if key in cache:
            item = cache[key]
            try:
                raw = b"".join(iter_bytes(self.root, item["blob"], max_bytes=PDF_BYTES))
            except ValueError:
                # Never replace damaged evidence. A missing object can be fetched again.
                del cache[key]
                self._save()
            else:
                return raw, item["fetched"], url
        failed = failures.get(key, {})
        if failed.get("terminal"):
            raise HTTPProviderError("PDF_ROUTE_EXHAUSTED", transport_reason=failed["reason"])
        if failed.get("retry_at", "") > self.now().isoformat():
            raise Paused("SOURCE_COOLDOWN")
        try:
            raw, fetched, _ = self._request("pdf", {"source": provider, "path": path})
        except HTTPProviderError as exc:
            # A partial local allowance says nothing about the health of this attachment.
            if exc.transport_reason == "PDF_SIZE_LIMIT" and self._last_pdf_limit < PDF_BYTES:
                raise Paused("PDF_LIMIT") from exc
            attempts = failed.get("attempts", 0) + 1
            reason = exc.transport_reason or "HTTP_ERROR"
            terminal = attempts >= 3 or reason == "PDF_FORMAT_INVALID" or (
                reason == "PDF_SIZE_LIMIT" and self._last_pdf_limit == PDF_BYTES)
            failures[key] = {"attempts": attempts, "reason": reason, "terminal": terminal,
                             "retry_at": (self.now()+timedelta(seconds=60 * attempts)).isoformat()}
            self._save()
            if terminal:
                raise HTTPProviderError("PDF_ROUTE_EXHAUSTED", transport_reason=reason) from exc
            raise
        blob = put_blob(self.root, raw, max_bytes=PDF_BYTES, encoding="bytes+zlib")
        cache[key] = {"blob": blob, "fetched": fetched}
        failures.pop(key, None)
        self._save()
        return raw, fetched, url

    def _download_body(self, row):
        route = {"provider": row["source"], "path": row["attachment_path"],
                 "document_id": row["document_id"]}
        try:
            if not route["path"]:
                raise HTTPProviderError("公告无可核的原始附件地址", category="FORMAT")
            raw, fetched, _ = self._route_pdf(route)
        except (HTTPProviderError, Paused) as primary:
            if isinstance(primary, Paused) and str(primary) != "SOURCE_COOLDOWN":
                raise
            if row["source"] not in {"sse", "szse"}:
                raise
            try:
                route = self._mirror_route(row)
                raw, fetched, _ = self._route_pdf(route)
            except (HTTPProviderError, ValueError, KeyError, Paused) as mirror:
                if str(mirror) == "PDF_ROUTE_EXHAUSTED" and str(primary) == "PDF_ROUTE_EXHAUSTED":
                    raise
                raise ValueError(f"原附件失败：{primary}；备用核对失败：{mirror}") from mirror
        return raw, fetched, {**route, "url": attachment(route["provider"], route["path"])}

    def _cost_attestation(self, row, staged, fact):
        from china_stock_sim.market.disclosure_restatement import (
            attestation_evidence,
            attestation_route,
        )

        route = attestation_route(self.store, row, fact, self.now())
        support = staged.get("cost_attestation") or {}
        if (not support or support.get("source_page_ref") != route["source_page_ref"]
                or support.get("document_id") != route["document_id"] or support.get("path") != route["path"]):
            raw, fetched, _ = self._route_pdf(route)
            blob = self._cached_blob(route)
            support = {"document_id": route["document_id"], "path": route["path"], "source_page_ref": route["source_page_ref"],
                       "blob": blob, "fetched": fetched}
            staged["cost_attestation"] = support
            self._save()
        else:
            try:
                raw = b"".join(iter_bytes(self.root, support["blob"], max_bytes=PDF_BYTES))
            except ValueError:
                # The next authorized slice may recover missing bytes; never overwrite a corrupt original.
                staged.pop("cost_attestation", None)
                self._save()
                raise
        if self.remaining() < 8:
            raise Paused("SLICE_TOO_SHORT")
        readback = attestation_evidence(self.parser(raw, 8), fact)
        if not readback:
            raise ValueError("已核目录中的鉴证原件未证明同一主体、期间或调整金额")
        citation = {**route, "assertion_sha256": digest(fact), "verification": readback, "disclosure_blob": support["blob"], "fetched_at": support["fetched"],
                    "dependencies": [route["coverage_ref"], route["source_page_ref"]]}
        source = self.repo.save_raw(citation)
        ctx = staged["parsed"]["financial_context"]
        ctx["historical_only"] = {"years": fact["years"], "statement": fact["statement"],
                                  "referenced_titles": fact["referenced_titles"], "attestation_ref": source,
                                  "coverage_ref": route["coverage_ref"]}
        staged["parsed_at"] = max(aware_time(staged["parsed_at"]), aware_time(support["fetched"]),
                                  aware_time(route["coverage_available_at"]), aware_time(route["published_at"]), self.now()).isoformat()

    def _verified_peer_attestation(self, notice, staged, fact):
        """Bind the same issuer PDF to a direct route or its uniquely proved official mirror."""
        row = notice["payload"]
        route = staged.get("attachment") or {}
        direct = route.get("provider") == row["source"] and route.get("document_id") == row["document_id"]
        mirror = None
        if not direct and row["source"] in {"sse", "szse"} and route.get("provider") == "cninfo":
            proof = self.store.current_coverage(row["code"][:2], row["date"], row["date"], self.now())
            if (proof and proof["provider"] == "cninfo" and proof["raw_ref"] == route.get("match_ref")
                    and proof["available_at"] == route.get("match_available_at")):
                self.repo.by_ids([proof["id"]])
                peers = [r for r in self.repo.by_ids(proof["payload"]["member_ids"]) if
                         r["provider"] == "cninfo" and source_match_key(r["payload"]) == source_match_key(row)]
                if len(peers) == 1:
                    peer = peers[0]
                    if (peer["payload"]["document_id"] == route.get("document_id")
                            and peer["payload"]["attachment_path"] == route.get("path")):
                        mirror = peer["id"]
        if not direct and mirror is None:
            return None
        matches = []
        for doc in self.store.documents(row["code"], row["date"], row["date"], cutoff=self.now(), verify=False):
            body = doc["payload"]
            ctx = body.get("financial_context") or {}
            historical = ctx.get("historical_only") or {}
            if (not historical.get("attestation_ref") or ctx.get("cost_reclassification") != fact
                    or mirror is not None and body["catalog_observation_id"] != mirror
                    or body.get("pdf") != staged["blob"] or not self.store.attestation_current(doc, self.now())):
                continue
            peer, = self.repo.by_ids([body["catalog_observation_id"]])
            other = peer["payload"]
            attachment = body.get("attachment_source") or {}
            if (other["source"] != row["source"] and attachment.get("provider") == other["source"]
                    and attachment.get("document_id") == other["document_id"]
                    and source_match_key(other) == source_match_key(row)):
                self.repo.by_ids([doc["id"]])
                matches.append(historical)
        return matches[0] if len(matches) == 1 else None

    def _body(self, notice, known):
        row = notice["payload"]
        doc_key = (row["code"], row["document_id"])
        existing = known.get(row["document_id"])
        same_catalog = existing and existing["payload"]["catalog_observation_id"] == notice["id"]
        version = existing["payload"].get("extractor_version") if same_catalog else None
        if same_catalog and row["category"] == "CORRECTION" and not _review_current(existing["payload"]):
            version = None
        # Versions 7 and 8 refine correction metadata. Reuse unrelated verified documents.
        if version == EXTRACTOR_VERSION or (version in (6, 7) and EXTRACTOR_VERSION == 8
                and not (row["category"] == "CORRECTION" and ("前期会计差错更正" in row["title"] or "前期重大会计差错" in row["title"]
                     or "更正后的" in row["title"]))):
            historical = (existing["payload"].get("financial_context") or {}).get("historical_only") or {}
            current = self.store.attestation_current(existing, self.now())
            if current:
                try:
                    self.repo.by_ids([existing["id"]])
                except ValueError:
                    if not historical.get("attestation_ref"):
                        raise
                else:
                    self.document_proofs[doc_key] = existing["id"]
                    if document_needs_review(row, existing["payload"]):
                        self.issues.append({"scope": list(doc_key), "kind": "DOCUMENT_FIELDS_PENDING",
                             "evidence_reason": (existing["payload"].get("financial_context") or {}).get("review_reason")
                             or existing["payload"].get("parse_state")})
                    return
        token = digest([row["code"], row["document_id"]])
        if token in self.touched:
            return
        self.touched.add(token)
        if (not row["attachment_path"] and row["source"] == "cninfo" and not same_catalog
                and self.state["attachments"].get(token, {}).get("observation") != notice["id"]):
            self.issues.append({"scope": list(doc_key), "kind": "MISSING_PDF_ROUTE"})
            return
        if self.parser is pdf_pages and find_spec("pypdf") is None:
            self.issues.append({"scope": list(doc_key), "kind": "PDF_PARSER_UNAVAILABLE"})
            return
        try:
            self.repo.by_ids([notice["id"]])
            # Pin the downloaded proof before parsing or taking the shared writer lock.
            staged = self.state["attachments"].get(token)
            if staged and staged["observation"] == notice["id"]:
                blob, fetched = staged["blob"], staged["fetched"]
                raw = b"".join(iter_bytes(self.root, blob, max_bytes=PDF_BYTES))
            elif same_catalog:
                blob, fetched = existing["payload"]["pdf"], existing["fetched_at"]
                raw = b"".join(iter_bytes(self.root, blob, max_bytes=PDF_BYTES))
                staged = {"observation": notice["id"], "blob": blob, "fetched": fetched}
                self.state["attachments"][token] = staged
                if "attachment_source" in existing["payload"]:
                    staged["attachment"] = existing["payload"]["attachment_source"]
            else:
                raw, fetched, source = self._download_body(row)
                blob = self._cached_blob(source)
                staged = {"observation": notice["id"], "blob": blob, "fetched": fetched,
                          "attachment": source}
                self.state["attachments"][token] = staged
                self._save()
            _bind_scan_attempts(staged)
            left = self.remaining()
            if left <= 0:
                raise Paused("DECISION_RESERVE")
            parsed = staged.get("parsed")
            if (not isinstance(parsed, dict) or parsed.get("extractor_version") != EXTRACTOR_VERSION
                    or row["category"] == "CORRECTION" and not _review_current(parsed)):
                if left < 8:
                    raise Paused("SLICE_TOO_SHORT")
                try:
                    pages = self.parser(raw, 8)
                except ValueError as exc:
                    if not str(exc).startswith("公告 PDF 解析") or "越界" in str(exc):
                        raise
                    # Retry a slow parser from pinned bytes, without a second download.
                    if self.remaining() < 20:
                        raise Paused("SLICE_TOO_SHORT") from exc
                    try:
                        pages = self.parser(raw, 20)
                    except ValueError:
                        if self.parser is not pdf_pages or self.remaining() < 45:
                            raise
                        # An empty text layer enters the existing review-only OCR path.
                        pages = [""]
                data = extract(pages, row["title"], row["category"])
                if (self.parser is pdf_pages and row["category"] == "CORRECTION"
                        and row["title"].endswith("前期重大会计差错更正专项说明的审核报告")
                        and pages and pages[0].strip() and any(not p.strip() for p in pages)):
                    from china_stock_sim.market.disclosure_multi_period import mixed_report

                    if staged.get("ocr_failures", 0) >= 2:
                        raise ValueError("OCR_UNAVAILABLE")
                    if self.remaining() < 45:
                        raise Paused("SLICE_TOO_SHORT")
                    scanned = scan_pages(raw, min(110, self.remaining()))
                    data["mixed_report"] = mixed_report(pages, scanned)
                    data["scan_rule"] = SCAN_RULE
                if self.parser is pdf_pages and not any(page.strip() for page in pages):
                    if staged.get("ocr_failures", 0) >= 2:
                        self.issues.append({"scope": list(doc_key), "kind": "DOCUMENT_FIELDS_PENDING",
                                            "evidence_reason": "OCR_UNAVAILABLE"})
                        return
                    sha = blob["_evidence_ref"]["sha256"]
                    if sha not in self._scan_cache:
                        if self.remaining() < 45:
                            raise Paused("SLICE_TOO_SHORT")
                        scanned = scan_pages(raw, min(110, self.remaining()))
                        # Hold at most one paper while resolving a mirror.
                        self._scan_cache = {sha: scanned}
                    pages = self._scan_cache[sha]
                    # OCR is a review aid, never an issuer assertion or a trading field.
                    if row["category"] == "CORRECTION":
                        from china_stock_sim.market.disclosure_restatement import scan_identifiers

                        data["scan_identifiers"] = scan_identifiers(pages)
                        data["scan_rule"] = SCAN_RULE
                    data["ocr_review"] = {"engine": "Vision", "pages": [
                        {"page": page.number, "characters": len(page), "excerpt": page[:600]}
                        for page in pages]}
                    data["fields"] = {}
                    data["period_end"] = None
                    data["financial_context"] = {"review_reason": "OCR_REVIEW_REQUIRED"}
                if "ocr_review" not in data and row["category"] in {"RISK", "WITHDRAWAL", "CORRECTION"}:
                    data["source_excerpt"] = " ".join(pages[0].split())[:600] if pages else ""
                data["explicit_related"] = row["explicit_related"]
                origin = staged.get("attachment", {})
                staged.update(parsed=data, parsed_at=max(
                    aware_time(fetched), aware_time(notice["available_at"]), self.now(),
                    aware_time(origin.get("match_available_at", fetched))).isoformat())
                self.state["attachments"][token] = staged
                self._save()
            context = staged["parsed"].get("financial_context") or {}
            fact = context.get("cost_reclassification")
            if fact:
                if fact["issuer_code"] != row["code"][2:] or fact["signed_on"] > row["date"]:
                    raise ValueError("公告正文发行人或签署日与目录不符")
                peer = self._verified_peer_attestation(notice, staged, fact)
                if peer is None:
                    self._cost_attestation(row, staged, fact)
                else:
                    context["historical_only"] = peer
                    staged["parsed_at"] = self.now().isoformat()
            proof = self.store.publish_document(notice, staged["parsed"], blob, fetched,
                                                staged["parsed_at"], attachment=staged.get("attachment"))
            emit_event("disclosure.document", target_session=self.state.get("target"),
                       request_id=token, source_identity=notice["id"], reason=staged["parsed"]["parse_state"],
                       operation_id=proof, extractor_version=EXTRACTOR_VERSION, observed_at=staged["parsed_at"])
            self.document_proofs[doc_key] = proof
            del self.state["attachments"][token]
            self._save()
            if document_needs_review(row, staged["parsed"]):
                self.issues.append({"scope": list(doc_key), "kind": "DOCUMENT_FIELDS_PENDING",
                     "evidence_reason": (staged["parsed"].get("financial_context") or {}).get("review_reason")
                     or staged["parsed"].get("parse_state")})
        except (HTTPProviderError, ValueError, KeyError, RuntimeError, Paused) as exc:
            if str(exc) in {"OCR_UNAVAILABLE", "OCR_EMPTY"}:
                item = self.state["attachments"][token]
                item["ocr_failures"] = item.get("ocr_failures", 0) + 1
                self._save()
                if item["ocr_failures"] >= 2:
                    self.issues.append({"scope": list(doc_key), "kind": "DOCUMENT_FIELDS_PENDING",
                                        "evidence_reason": str(exc)})
                    return
            kind = "DOCUMENT_FIELDS_PENDING" if str(exc) == "PDF_ROUTE_EXHAUSTED" else "DOCUMENT_PENDING"
            self.issues.append({"scope": list(doc_key), "kind": kind, "reason": str(exc),
                                "evidence_reason": getattr(exc, "transport_reason", None)})

    def _bodies(self, code, start, end):
        docs = self.store.documents(code, start, end, cutoff=self.now(), verify=False)
        known = {doc["payload"]["document_id"]: doc for doc in docs}
        rows = self._notices(start, end, code=code)
        # Switch the order for holdings without losing recent risk/correction rows.
        rows.sort(key=lambda r: r["payload"]["category"] not in {"RISK", "WITHDRAWAL", "CORRECTION"})
        for notice in rows:
            self._body(notice, known)
        return rows

    def _issuer_and_candidate(self, code, notice, end, start, *, financial_history_start=None):
        org = notice["payload"].get("issuer_id")
        stock = f"{code[2:]},{org}" if org and re.fullmatch(r"[A-Za-z0-9_-]{2,80}", org) else None
        # First use the observed current notice, then only a bounded issuer history
        # when comparable reports/guidance cannot be obtained from existing facts.
        history = (date.fromisoformat(financial_history_start or start)-timedelta(days=500)).isoformat()
        known = {r["payload"]["document_id"]: r
                 for r in self.store.documents(code, start, end, cutoff=self.now(), verify=False)}
        recent = [r for r in self._notices(start, end, code)
                  if r["payload"]["category"] in DISCOVERY_TYPES | {"WITHDRAWAL", "RISK"}]
        for row in recent:
            if self.remaining() <= 0:
                self.issues.append({"scope": [code, row["payload"]["document_id"]],
                                    "kind": "DOCUMENT_PENDING", "reason": "DECISION_RESERVE"})
                return
            self._body(row, known)
        if not self.store.current_coverage(code, history, end, self.now()) and not self.store.incremental_coverage(
                code, history, end, self.now()):
            self._try_window((code, history, end), stock)
        if self.remaining() <= 0:
            self.issues.append({"scope": [code], "kind": "CANDIDATE_DATA_PENDING"})
            return
        history_rows = self._notices(history, end, code)
        known = {r["payload"]["document_id"]: r for r in
                  self.store.documents(code, history, end, cutoff=self.now(), verify=False)}
        # The issuer window can introduce a second source or a new version
        # after the first pass. Never seal the pre-window list as complete.
        prior = {r["id"] for r in recent}
        recent = [r for r in history_rows if r["session"] >= start
                  and r["payload"]["category"] in DISCOVERY_TYPES | {"WITHDRAWAL", "RISK"}]
        for row in recent:
            if row["id"] not in prior:
                self._body(row, known)
        self._linked_bodies(code, recent, history_rows, known)
        for event in recent:
            if event["payload"]["category"] in DISCOVERY_TYPES and self.remaining() > 0:
                self._comparables(code, event, history_rows, known)

        # Only new candidates reach this path. Confirm both originals after the issuer window closes.
        if any(r["payload"]["category"] == "CORRECTION" for r in recent) and self.remaining() > 0:
            result = self.store.query(code=code, start=history, end=end, cutoff=self.now(), limit=500, complete=True)
            if result.state == "READY":
                resolved = set()
                for row in result.data["notices"]:
                    ctx = (row.get("document") or {}).get("financial_context") or {}
                    if (ctx.get("historical_only") or {}).get("paired_sha256"):
                        resolved.add(row["document_id"])
                        resolved.update(a["document_id"] for a in row.get("confirmed_catalog_aliases", []))
                self.issues[:] = [i for i in self.issues if not (
                    i["kind"] == "DOCUMENT_FIELDS_PENDING" and len(i["scope"]) == 2
                    and i["scope"][0] == code and i["scope"][1] in resolved
                    and i.get("evidence_reason") in {"MULTIPLE_PERIODS", "OCR_REVIEW_REQUIRED"})]

    def _linked_bodies(self, code, recent, history, known):
        # Same-source IDs are stronger than title/year similarity. Keep unresolved links explicit.
        by_id = {(r["provider"], r["payload"]["document_id"]): r for r in history}
        pending, visited = list(recent), set()
        while pending and self.remaining() > 0:
            notice = pending.pop()
            if notice["id"] in visited:
                continue
            visited.add(notice["id"])
            row = notice["payload"]
            links = row.get("explicit_related") or []
            proof = self.document_proofs.get((code, row["document_id"]))
            if proof and not links and row["category"] == "CORRECTION":
                parsed = self.repo.by_ids([proof])[0]["payload"]
                ctx = parsed.get("financial_context") or {}
                if ctx.get("document_role") == "CORRECTION_NOTICE" and ctx.get("issuer_security_code") == code[2:]:
                    title = ctx["original_title"]
                    period = quarter_report_period(title)
                    matches = [peer for peer in history if peer["provider"] == notice["provider"]
                               and peer["payload"].get("code") == code and row.get("issuer_id")
                               and peer["payload"].get("issuer_id") == row["issuer_id"]
                               and peer["payload"]["category"] == "REPORT"
                               and peer["payload"]["date"] == ctx["original_publication_date"] < row["date"]
                               and (peer["payload"]["title"] == title or period and
                                    quarter_report_period(peer["payload"]["title"]) == period)]
                    confirmed = False
                    if len(matches) == 1:
                        original = matches[0]
                        self._body(original, known)
                        orig_id = self.document_proofs.get((code, original["payload"]["document_id"]))
                        if original["payload"]["title"] == title:
                            confirmed = True
                        elif orig_id:
                            doc = self.repo.by_ids([orig_id])[0]
                            confirmed = report_title_fields(original, doc).get("title") == title
                    if not confirmed:
                        self.issues.append({"scope": [code, row["document_id"]],
                                            "kind": "RELATED_DOCUMENT_UNCONFIRMED"})

            tokens, invalid = related_tokens(links)
            if invalid:
                self.issues.append({"scope": [code, row["document_id"]],
                                    "kind": "RELATED_DOCUMENT_UNCONFIRMED"})
            for token in tokens:
                related = None
                if isinstance(token, str):
                    related = by_id.get((notice["provider"], token))
                    if related is None and notice["provider"] == "cninfo" and token.isdigit():
                        related = by_id.get(("cninfo", "cn:" + token))
                if related is None:
                    self.issues.append({"scope": [code, row["document_id"]],
                                        "kind": "RELATED_DOCUMENT_UNCONFIRMED"})
                    continue
                if related["id"] not in visited:
                    self._body(related, known)
                    pending.append(related)
        if pending:
            self.issues.append({"scope": [code], "kind": "CANDIDATE_DATA_PENDING"})

    def _comparables(self, code, notice, history_rows, known):
        current = notice["payload"]
        proof = self.document_proofs.get((code, current["document_id"]))
        # A parsed conflict takes precedence over a period suggested by the title.
        period = (self.repo.by_ids([proof])[0]["payload"]["period_end"] if proof
                  else report_period(current["title"]))
        if not period:
            return
        reports = {period: notice} if current["category"] == "REPORT" else {}
        guides = []
        for previous in history_rows:
            row = previous["payload"]
            parsed = known.get(row["document_id"])
            has_document = bool(parsed and parsed["payload"]["catalog_observation_id"] == previous["id"])
            previous_period = parsed["payload"]["period_end"] if has_document else report_period(row["title"])
            if (row["document_id"] == current["document_id"]
                    or row["published_at"] > current["published_at"]):
                continue
            if (row["category"] == "FORECAST" or row["category"] in {"CORRECTION", "WITHDRAWAL"}
                    and "预告" in row["title"]) and (not has_document or previous_period in {None, period}):
                # The strategy can exclude a different period only with the matching PDF.
                guides.append(previous)
            if row["category"] == "REPORT" and previous_period:
                reports.setdefault(previous_period, previous)
        for guide in guides:
            self._body(guide, known)
        recent = list(reports.items())[:2]
        for _, record in recent:
            self._body(record, known)
        # A published rounded growth rate cannot establish the prior absolute
        # profit or its sign. Use the exact prior-year report where available.
        for recent_period, record in recent:
            body_id = self.document_proofs.get((code, record["payload"]["document_id"]))
            if body_id:
                extracted = self.repo.by_ids([body_id])[0]["payload"]["fields"].get("recurring_profit", {})
                if "previous_year" in extracted:
                    continue
            prior_period = f"{int(recent_period[:4])-1:04d}{recent_period[4:]}"
            if prior_period in reports:
                self._body(reports[prior_period], known)
            else:
                self.issues.append({"scope": [code, recent_period], "kind": "COMPARABLE_REPORT_PENDING",
                                    "missing_period": prior_period})

    def _charge_market_request(self):
        """Persist the one provider call about to leave the process under the collector lock."""
        used = self.state.get("market_requests", 0)
        if used >= target_limit(self.state, "market_requests"):
            raise RuntimeError("目标日行情请求额度已用完")
        save_state(self.target_path, {**self.state, "market_requests": used + 1})
        self.state["market_requests"] = used + 1

    def _run(self, as_of, start, end, days, holding_start, priority, open_entries, download_market,
             pending_ranges):
        for code in priority:
            short = start if code in open_entries else holding_start
            history = (date.fromisoformat(start)-timedelta(days=500)).isoformat() if code in open_entries else short
            self._try_window((code, history, end))
            self._bodies(code, short, end)
        complete_required = True
        scopes = [(market, day, day) for day in days for market in MARKETS]
        if self.state.get("quota_contract") and self.state.get("last_result"):
            gaps = {(row["market"], row["date"]) for row in self.state["last_result"]["missing_windows"]}
            attempted = self.state.get("last_directory_market")
            # An unfinished, many-page venue must leave its peer a turn after yielding.
            scopes.sort(key=lambda s: (s[:2] not in gaps, s[0] == attempted))
        for scope in scopes:
            before = self.round["directories"]
            self._try_window(scope)
            if self.round["directories"] > before:
                self.state["last_directory_market"] = scope[0]
            complete_required &= scope in self.completed
        candidates = self.state["candidates"]
        if complete_required:
            candidates = self.state["candidates"] = {}
            for notice in self._notices(start, end):
                row = notice["payload"]
                if (row["category"] in DISCOVERY_TYPES and re.fullmatch(r"(?:SH60[0135]|SZ00[0123])\d{3}", row["code"])
                        and row["code"] not in priority
                        and row["code"] not in candidates and len(candidates) < 8):
                    candidates[row["code"]] = notice["id"]
            self._save()
        elif candidates:
            # Partial new windows can carry forward the last sealed candidate set.
            # Honor proven historical membership while retiring obsolete document types.
            _, excluded = self.store.core_notices(self.repo.by_ids(list(candidates.values())))
            if excluded:
                candidates = self.state["candidates"] = {
                    code: identity for code, identity in candidates.items() if identity not in excluded}
        market_result = None
        bounded = self.state.get("quota_contract") == "TARGET_RESOURCES"
        allowance = resource_balance(self.state)["remaining_market_requests"] if bounded else 32
        # Once both directories are sealed, price work cannot depend on PDF parsing.
        earlier = None
        if complete_required and self.earlier_start and bounded:
            try:
                earlier = self._earlier_candidates(start, self.earlier_start, priority)
            except (ValueError, RuntimeError, OSError) as exc:
                earlier = {"state": "PARTIAL", "issues": [{"kind": "EARLIER_SOURCE_PENDING",
                                                         "reason": type(exc).__name__}]}
        reserve = 0
        if (download_market and earlier and earlier.get("codes") and candidates and not priority
                and allowance >= 8 and self.remaining() >= 20):
            # Reserve inside the existing target cap. Holdings and pending obligations keep priority.
            reserve = min(4 * len(earlier["codes"]), allowance // 4)
        if download_market and (priority or candidates) and allowance and self.remaining() >= 5:
            dispatched_before = self.state.get("market_requests", 0)
            try:
                update = self.market.update(DataRequest(
                    as_of, candidates=tuple(candidates), holdings=priority,
                    history_sessions=20, pending_event_ranges=pending_ranges),
                    download=True, max_requests=allowance - reserve,
                    budget_seconds=min(60, max(5, int(self.remaining()) - (15 if reserve else 0))), reuse_business_session=True,
                    index_history_code="SH000300", clock=self.clock,
                    before_provider_request=self._charge_market_request if bounded else None)
                market_result = {"state": update["state"], "requests": update["requests_this_run"],
                                 "job_id": update["job_id"]}
            except (ValueError, RuntimeError, OSError) as exc:
                market_result = {"state": "PARTIAL", "requests": self.state.get("market_requests", 0) - dispatched_before}
                self.issues.append({"kind": "MARKET_GAPS", "reason": str(exc)})
        if (download_market and (priority or candidates)
                and (market_result is None or market_result["state"] != "COMPLETE")):
            self.issues.append({"kind": "MARKET_INPUT_NOT_COMPLETE"})
        if complete_required and self.earlier_start and download_market and candidates and market_result:
            missing = self._missing_bars(candidates, as_of)
            market_result.update(as_of=as_of, missing_bars=missing)
            for code in missing:
                self.issues.append({"kind": "CANDIDATE_BAR_PENDING", "scope": [code, as_of]})
        if earlier and earlier.get("codes"):
            price_start = self.monotonic()
            self._earlier_market_work(as_of, earlier, download_market)
            earlier["price_seconds"] = self.monotonic() - price_start
        if complete_required:
            for code, notice_id in candidates.items():
                if self.remaining() <= 0:
                    self.issues.append({"scope": [code], "kind": "CANDIDATE_DATA_PENDING"})
                    break
                notice = self.repo.by_ids([notice_id])[0]
                latest = next((row for row in self._notices(start, end, code)
                               if row["payload"]["document_id"] == notice["payload"]["document_id"]),
                              None)
                if latest:
                    try:
                        self._issuer_and_candidate(code, latest, end, start)
                    except (ValueError, OSError, Paused) as exc:
                        self.issues.append({"kind": "CANDIDATE_DATA_PENDING", "scope": [code],
                                            "reason": type(exc).__name__})
        if earlier and earlier.get("codes"):
            self._earlier_bodies(earlier, start, end)
        self.earlier_result = earlier
        return complete_required, market_result

    def _earlier_candidates(self, start, earlier_start, priority):
        primary = self.state["candidates"]
        slots = 8 - len(primary)
        if (self.remaining() < 5 or slots <= 0
                or self.state.get("quota_contract") != "TARGET_RESOURCES"):
            return {"state": "SKIPPED", "reason": "PRIMARY_WORK_OR_BUDGET"}
        earlier_end = date.fromisoformat(start) - timedelta(days=1)
        if (earlier_end - date.fromisoformat(earlier_start)).days > 14:
            return {"state": "SKIPPED", "reason": "EARLIER_DIRECTORY_UNAVAILABLE"}
        # Use the same point-in-time directory membership and ranking as strategy inputs.
        known = self.now().isoformat()
        found = {}
        for venue in MARKETS:
            scope = self.market.disclosures(market=venue, start=earlier_start,
                end=earlier_end.isoformat(), knowledge_cutoff=known, limit=500, complete=True)
            if not scope.ready or not scope.observation_ids:
                return {"state": "SKIPPED", "reason": "EARLIER_DIRECTORY_UNAVAILABLE"}
            for row in scope.data["notices"]:
                code = row["code"]
                if (row["category"] not in DISCOVERY_TYPES or not code.startswith(venue)
                        or not re.fullmatch(r"(?:SH60[0135]|SZ00[0123])\d{3}", code)
                        or code in priority or code in primary or row["observation_id"] not in scope.observation_ids):
                    continue
                key = (row["published_at"], code, row["document_id"])
                if code not in found or key > found[code][0]:
                    found[code] = (key, row["observation_id"])
        codes = sorted(found, key=lambda code: found[code][0], reverse=True)[:slots]
        if not codes:
            return {"state": "COMPLETE", "codes": [], "requests": 0}
        return {"codes": codes, "observations": {code: found[code][1] for code in codes},
                "market": None, "requests": 0, "issues": []}

    def _missing_bars(self, codes, day):
        missing = []
        for code in codes:
            try:
                result = self.market.prices(code, day, day, knowledge_cutoff=self.now().isoformat())
                if result.ready and result.observation_ids and any(
                        r.get("date") == day and r.get("code") == code for r in result.data):
                    continue
            except (ValueError, RuntimeError, OSError):
                pass
            missing.append(code)
        return missing

    def _earlier_market_work(self, as_of, work, download):
        work["market_requested"] = download
        if not download:
            return
        before = self.state.get("market_requests", 0)
        allowance = resource_balance(self.state)["remaining_market_requests"]
        budget = min(60, int(self.remaining()))
        codes = work["codes"]
        if budget >= 5 and allowance:
            try:
                updated = self.market.update(
                    DataRequest(as_of, candidates=tuple(codes), history_sessions=20),
                    download=True, max_requests=allowance, budget_seconds=budget,
                    reuse_business_session=True, index_history_code="SH000300", clock=self.clock,
                    before_provider_request=self._charge_market_request)
                work["market"] = {"state": updated["state"], "job_id": updated["job_id"]}
            except (ValueError, RuntimeError, OSError) as exc:
                work["issues"].append({"kind": "EARLIER_MARKET_PENDING", "reason": type(exc).__name__})
        work["requests"] = self.state.get("market_requests", 0) - before
        work["as_of"] = as_of
        work["missing_bars"] = self._missing_bars(codes, as_of)
        for code in work["missing_bars"]:
            work["issues"].append({"kind": "EARLIER_BAR_PENDING", "scope": [code, as_of]})

    def _earlier_bodies(self, work, start, end):
        # Optional originals still yield to primary obligations. Keep their errors separate.
        deadline, primary = self.deadline, self.issues
        observations = work.pop("observations")
        remaining = max(0, 60 - work["price_seconds"])
        self.deadline = min(deadline, self.monotonic() + DECISION_SECONDS + remaining)
        self.issues = work["issues"]
        try:
            for code in work["codes"]:
                if primary or self.remaining() <= 0:
                    self.issues.append({"kind": "CANDIDATE_DATA_PENDING", "scope": [code]})
                    continue
                try:
                    notice, = self.repo.by_ids([observations[code]])
                    self._issuer_and_candidate(code, notice, end, self.earlier_start, financial_history_start=start)
                except (ValueError, KeyError, TypeError, RuntimeError, OSError, Paused) as exc:
                    self.issues.append({"kind": "EARLIER_SOURCE_PENDING", "scope": [code], "reason": type(exc).__name__})
        finally:
            self.issues, self.deadline = primary, deadline
        ready = not work["issues"] and (not work["market_requested"]
                                        or (work["market"] or {}).get("state") == "COMPLETE")
        work["state"] = "COMPLETE" if ready else "PARTIAL"
        work["issues"] = work["issues"][:16]

    def prewarm(self, *, start, end, market=None, download=False, budget_seconds=210, monotonic_deadline=None):
        """Verify or fill explicit closed calendar days using the normal directory proofs."""
        self._reset_run()
        start, end = session_date(start), session_date(end)
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        self.run_started = self.now()
        today = self.run_started.date()
        if not 0 <= (last-first).days < 10 or last >= today:
            raise ValueError("历史预热范围须为已结束的日期，最多10个自然日")
        if market is not None and market not in MARKETS:
            raise ValueError("未知公告市场")
        if type(budget_seconds) is not int or not 31 <= budget_seconds <= 300:
            raise ValueError("公告工作预算须为31到300秒")
        scopes = []
        for offset in range((last-first).days+1):
            day = (first+timedelta(days=offset)).isoformat()
            scopes.extend((code, day, day) for code in ((market,) if market else MARKETS))

        def inspect():
            for scope in scopes:
                proof = self.store.coverage(*scope, self.run_started, verify=False)
                if proof:
                    fetched_date = aware_time(proof["fetched_at"]).astimezone(ZONE).date()
                    if fetched_date > date.fromisoformat(scope[2]):
                        self._use_coverage(scope, proof)

        def report(state, **extra):
            return {"state": state, "start": start, "end": end,
                    "directories_complete": sum(scope in self.completed for scope in scopes),
                    "directories_required": len(scopes), "directories_reused": len(self.reused_windows),
                    "missing_windows": [{"market": code, "date": day} for code, day, stop in scopes
                                        if (code, day, stop) not in self.completed],
                    "issues": self.issues, **extra}

        if not download:
            inspect()
            return report("READ_ONLY")
        try:
            with collector_lock(self.state_dir/"collector.lock"):
                inspect()
                if len(self.completed) == len(scopes):
                    return report("UNCHANGED")
                self.cutoff = datetime.combine(today + timedelta(days=1), datetime.min.time(), ZONE)
                self.target_path = self.state_dir/f"prewarm-{today}.json"
                self.state = state_value(self.target_path, {
                    "prewarm_date": today.isoformat(), "batches": 0, "seconds": 0,
                    "directories": 0, "completed": {}, "status": None})
                if self.state["prewarm_date"] != today.isoformat():
                    raise ValueError("公告预热恢复身份不一致")
                if self.state.get("last_result"):
                    self._grant_work([{"market":m, "date":d} for m,d,_ in scopes
                                      if (m,d,d) not in self.completed], self.state["last_result"], end,
                                     budget_seconds, prewarm=True)
                if (self.state["batches"] >= self.state.get("granted_limits", {}).get("batches", 2)
                        or self.state["seconds"] + 31 > target_limit(self.state, "seconds")
                        or self.state["directories"] >= target_limit(self.state, "directories")):
                    return report("PARTIAL", reason="PREWARM_BUDGET_EXHAUSTED")
                self._load_cooldown()
                started, reserve = self._start_batch(
                    budget_seconds, keep_from=(today-timedelta(days=10)).isoformat(),
                    keep_scopes=set(scopes), monotonic_deadline=monotonic_deadline)
                for scope in scopes:
                    self._try_window(scope)
                    if self.issues and self.issues[-1]["kind"] == "MARKET_WRITER_BUSY":
                        break
                status = "COMPLETE" if len(self.completed) == len(scopes) else "PARTIAL"
                result = report(status, round=self._finish_batch(started, reserve),
                                batches=self.state["batches"])
                self.state.update(status=status, last_result=result)
                self._save()
                return result
        except Paused as exc:
            return report("PARTIAL", reason=str(exc))

    def exhausted_state(self, as_of, target):
        state = state_value(self.state_dir/f"target-{target}.json", {})
        if (state.get("as_of") != as_of or state.get("target") != target
                or state.get("status") != "PARTIAL"
                or state.get("quota_contract") == "TARGET_RESOURCES" and state.get("last_result", {}).get("missing_windows")
                or not (target_exhausted(state) or state.get("directories", 0) >= target_limit(state, "directories"))):
            return None
        return state

    def exhausted_wait(self, state, start, now):
        """An absent necessary proof suffices to continue waiting, never to trade."""
        end = now.date().isoformat()
        if not 0 <= (now.date() - date.fromisoformat(start)).days <= 14:
            return None
        missing = []
        for market in MARKETS:
            if self.store.current_coverage(market, start, end, now):
                continue
            day = now.date()
            while day >= date.fromisoformat(start):
                token = day.isoformat()
                if not self.store.current_coverage(market, token, token, now):
                    missing.append({"market": market, "date": token})
                day -= timedelta(days=1)
        if missing:
            if state.get("quota_contract") == "TARGET_RESOURCES" and any(
                    self.store.coverage(g["market"], g["date"], g["date"], now, verify=False)
                    for g in missing):
                return None
            return {"quota": digest(state), "missing_windows": missing,
                    **(resource_balance(state) if state.get("quota_contract") else {"remaining_batches": 0}),
                    "directories_complete": (now.date() - date.fromisoformat(start)).days * 2 + 2 - len(missing),
                    "directories_required": (now.date() - date.fromisoformat(start)).days * 2 + 2,
                    "last_progress_at": state.get("last_progress_at"),
                    "directory_exhausted_at": state.get("directory_exhausted_at"),
                    "disclosure_batches": state["batches"],
                    "wake_condition": "NEW_WINDOW_PROOF_OR_TARGET_CUTOFF"}
        return None

    def run(self, *, as_of, target, holdings=(), orders=(), actions=(), download=False,
            download_market=False, budget_seconds=300, frozen=False, holding_since=None,
            pending_ranges=(), open_entries=(), monotonic_deadline=None, recover_historical_gaps=False, discovery_sessions=3):
        self._reset_run()
        as_of, target = session_date(as_of), session_date(target)
        if type(budget_seconds) is not int or not 31 <= budget_seconds <= 300:
            raise ValueError("公告工作预算须为31到300秒")
        pending = DataRequest(as_of, holdings=tuple(holdings), pending_orders=tuple(orders),
                              pending_actions=tuple(actions), pending_event_ranges=pending_ranges)
        open_entries = DataRequest(as_of, candidates=tuple(open_entries)).candidates
        open_entries = tuple(code for code in open_entries if code not in pending.ordered_codes)
        priority = (*pending.ordered_codes, *open_entries)
        if len(priority) > 32 or any(code[:2] not in MARKETS for code in priority):
            raise ValueError("持仓及未决公告范围最多32个沪深代码")
        self.target_path = self.state_dir/f"target-{target}.json"
        if recover_historical_gaps and not download:
            raise ValueError("历史缺口恢复须显式下载")
        if not download:
            return {"state": "READ_ONLY", "target": target,
                    "progress": state_value(self.target_path, {}).get("status")}
        if frozen:
            return {"state": "SKIPPED", "reason": "TARGET_ALREADY_FROZEN", "target": target}
        self.run_started = self.now()
        self.cutoff = datetime.fromisoformat(f"{target}T09:00:00+08:00")
        if self.run_started >= self.cutoff:
            return {"state": "MISSED_CUTOFF", "target": target}
        if self.run_started < datetime.fromisoformat(f"{as_of}T18:10:00+08:00"):
            return {"state": "WAITING_DATA", "reason": "MARKET_DAY_NOT_COMPLETE", "target": target}
        if type(discovery_sessions) is not int or discovery_sessions not in (3, 5):
            raise ValueError("公告补充发现期只支持3或5个交易日")
        self.earlier_start = None
        if discovery_sessions == 5:
            extended = self.market.calendar_operation("window", as_of, size=5, knowledge_cutoff=self.run_started.isoformat())
            if extended.ready and len(extended.data) == 5:
                self.earlier_start = extended.data[0]
        window = self.market.calendar_operation("window", as_of, size=3, knowledge_cutoff=self.run_started.isoformat())
        following = self.market.calendar_operation("next_session", as_of, knowledge_cutoff=self.run_started.isoformat())
        if not window.ready or not following.ready:
            return {"state": "WAITING_DATA", "reason": "TRADING_CALENDAR", "target": target}
        if following.data != target or window.data[-1] != as_of:
            raise ValueError("公告目标必须是行情截止的下一真实交易日")
        start = window.data[0]
        end = self.run_started.date().isoformat()
        older_start = (date.fromisoformat(as_of)-timedelta(days=9)).isoformat()
        days = [(date.fromisoformat(end)-timedelta(days=n)).isoformat()
                for n in range((date.fromisoformat(end)-date.fromisoformat(start)).days+1)]
        if len(days) > 32:
            return {"state": "WAITING_DATA", "reason": "DISCOVERY_RANGE_TOO_WIDE", "target": target}
        holding_start = session_date(holding_since) if holding_since else start
        if not 0 <= (date.fromisoformat(start)-date.fromisoformat(holding_start)).days <= 370:
            raise ValueError("持仓补查起点越界")
        try:
            with collector_lock(self.state_dir/"collector.lock"):
                return self._collect(as_of, target, start, end, days, older_start,
                                     holding_start, priority, open_entries, budget_seconds, download_market,
                                     pending.pending_event_ranges, monotonic_deadline=monotonic_deadline,
                                     recover_historical_gaps=recover_historical_gaps)
        except Paused as exc:
            return {"state": "PARTIAL", "target": target, "reason": str(exc)}

    def _collect(self, as_of, target, start, end, days, older, holding_start, priority, open_entries, budget,
                 download_market, pending_ranges, *, monotonic_deadline=None, recover_historical_gaps=False):
        self.state = state_value(self.target_path, {
            "target": target, "as_of": as_of, "quota_contract": "TARGET_RESOURCES",
            "batches": 0, "seconds": 0,
            "directories": 0, "pdf_count": 0, "pdf_bytes": 0, "attachments": {},
            "candidates": {}, "completed": {}, "status": None})
        if self.state["target"] != target or self.state["as_of"] != as_of:
            raise ValueError("公告目标恢复身份不一致")
        scope = {"priority": list(priority), "holding_since": holding_start,
                 "download_market": download_market,
                 "pending_ranges_sha256": digest(
                     [[x.code, x.start, x.end, list(x.event_ids)] for x in pending_ranges])}
        if self.earlier_start:
            scope["earlier_start"] = self.earlier_start
        if open_entries:
            scope["open_entries"] = list(open_entries)
        def related_documents():
            relevant = set(priority) | set(self.state.get("candidates", {}))
            relevant.update(self.state.get("earlier_codes", []))
            identities = []
            history = (date.fromisoformat(start)-timedelta(days=500)).isoformat()
            for code in sorted(relevant):
                # A provider switch can change the interpretation without changing a single PDF.
                catalogs = self.repo.select("disclosure_coverage", code=code, start=start, end=end,
                                            cutoff=self.now(), verify=False)
                identities.append((code, "catalogs", sorted(c["id"] for c in catalogs
                                  if c["payload"]["start"] <= history)))
                for doc in self.store.documents(code, history,
                                                end, cutoff=self.now(), verify=False):
                    identity = (code, doc["id"])
                    if ((doc["payload"].get("financial_context") or {}).get("historical_only") or {}).get("attestation_ref"):
                        try:
                            self.repo.by_ids([doc["id"]])
                            current = self.store.attestation_current(doc, self.now())
                        except ValueError:
                            current = False
                        identity += (current,)
                    identities.append(identity)
            # Market directory membership, including a switch back to the previous feed.
            for venue in MARKETS:
                versions = self.repo.select("disclosure_coverage", code=venue, start=self.earlier_start or start,
                                            end=end, cutoff=self.now(), verify=False)
                identities.append(sorted(c["id"] for c in versions if c["payload"]["start"] == c["session"]))
                expired = sorted(c["id"] for c in versions if self.store.expired_market_snapshot(c, self.now()))
                if expired:
                    identities.append(["expired", expired])
            return digest(identities)

        def current_notices():
            identity = [EXTRACTOR_VERSION, PAIRING_RULE, SCAN_RULE, OPINION_RULE,
                        [r["id"] for r in self._notices(self.earlier_start or start, end)]]
            if self.earlier_start and download_market:
                identity.append("price-before-documents")
            return digest(identity)

        previous_scope = self.state.get("scope") or {}
        same_discovery = (self.state.get("end") == end
                          and {**previous_scope, "download_market": download_market} == scope
                          and self.state.get("discovery_identity") == current_notices()
                          and ("document_identity" not in self.state or self.state["document_identity"] == related_documents()))
        same_input = same_discovery and previous_scope == scope
        previous_optional = (self.state.get("last_result") or {}).get("earlier_collection") or {}
        retry_optional = previous_optional.get("retry_at")
        optional_due = bool(retry_optional and self.now() >= aware_time(retry_optional))
        # A completed collection is reusable only while the day-specific bars remain valid.
        if same_input and download_market and self.earlier_start:
            prior_codes = [*self.state.get("candidates", {}), *previous_optional.get("codes", [])]
            previously_missing = previous_optional.get("missing_bars", [])
            if (self._missing_bars([c for c in prior_codes if c not in previously_missing], as_of)
                    and not any(i.get("kind") == "CANDIDATE_BAR_PENDING"
                                for i in self.state.get("last_result", {}).get("issues", []))):
                same_input = same_discovery = False
        if (same_input and not optional_due
                and self.state.get("issuer_window_bodies_checked") is True
                and self.state.get("status") == "COMPLETE" and self.state.get("scope") == scope
                and self.state.get("end") == end):
            previous = self.state.get("last_result") or {}
            return {"state": "UNCHANGED", "target": target, "reason": "DISCLOSURE_COLLECTION_COMPLETE",
                    "progress": {**previous, **resource_balance(self.state), "advanced": False,
                                 "round": {}, "earlier_collection": {
                                     **(previous.get("earlier_collection") or {}), "requests": 0}}}
        if recover_historical_gaps:
            previous = self.state.get("last_result") or {}
            gaps = previous.get("missing_windows", [])
            if (self.state.get("quota_contract") or self.state["batches"] != 2 or self.state.get("status") != "PARTIAL"
                    or self.state.get("historical_gap_recovery")
                    or self.state.get("scope") != scope or self.state.get("end") != end
                    or not 1 <= len(gaps) <= 2
                    or any(row["market"] not in MARKETS or row["date"] not in days
                           or row["date"] >= as_of for row in gaps)):
                return {"state": "PARTIAL", "target": target, "reason": "HISTORICAL_GAP_RECOVERY_NOT_ELIGIBLE"}
        previous = self.state.get("last_result") or {}
        if previous_optional:
            # Returning a prior checkpoint must not report the previous provider calls again.
            previous = {**previous, "earlier_collection": {**previous_optional, "requests": 0}}
        retry = previous.get("next_retry_at")
        def missing_locally(gap):
            market, day = gap["market"], gap["date"]
            return self.store.current_coverage(market, day, day, self.now()) is None

        previous_gaps = previous.get("missing_windows") or []
        gaps = [gap for gap in previous_gaps if missing_locally(gap)] if same_discovery else []
        proof_arrived = same_discovery and len(gaps) < len(previous_gaps)
        if previous and self.state.get("quota_contract") == "TARGET_RESOURCES":
            # A new extraction or document identity invalidates the previous
            # discovery summary even when dates and the financial scope still match.
            if not same_discovery:
                gaps = [{"market":m, "date":d} for d in days for m in MARKETS
                        if missing_locally({"market":m, "date":d})]
                previous = {**previous, "end":end, "directories_required":2*len(days),
                            "directories_complete":2*len(days)-len(gaps), "missing_windows":gaps}
            issuers = self._pending_issuer_windows(previous, start, end, holding_start, priority, open_entries)
            resource_wait = bool(gaps or issuers) and any(
                _waits_for_directory_reserve(i) for i in previous.get("issues", []))
            if not same_input or not retry or self.now() >= aware_time(retry) or resource_wait:
                if self._grant_work(gaps, previous, end, budget, issuer_windows=issuers, resource_wait=resource_wait):
                    retry = None
        if (target_exhausted(self.state) and not recover_historical_gaps or
                self.state["seconds"] + 31 > target_limit(self.state, "seconds")):
            return {"state":"PARTIAL", "target":target, "reason":"TARGET_BUDGET_EXHAUSTED",
                    "progress":{**previous, **resource_balance(self.state)}}
        if gaps and self.state.get("quota_contract") == "TARGET_RESOURCES":
            protected = AFTER_MIDNIGHT_SECONDS if end < target else 0
            room = target_limit(self.state, "seconds") - self.state["seconds"] - protected
            if min(room, budget, (self.cutoff - self.now()).total_seconds()) < DIRECTORY_MIN_SECONDS:
                return {**previous, "state": "PARTIAL", "target": target, "round": {},
                        "reason": "SLICE_TOO_SHORT", **resource_balance(self.state)}
        if (same_input and not proof_arrived and retry and self.now() < aware_time(retry)
                and not recover_historical_gaps and not optional_due):
            return {**previous, "round": {}, "reused_market_update": None,
                    "reason": previous.get("wait_reason", "SOURCE_COOLDOWN")}
        try:
            self._load_cooldown()
        except Paused:
            # Cooldowns protect their providers at dispatch. Local proofs and independent
            # market supplementation can still progress under a resource-based target.
            if self.state.get("quota_contract") != "TARGET_RESOURCES" or (gaps and not priority and not proof_arrived):
                return {**previous, "state": "PARTIAL", "target": target, "round": {},
                        "reused_market_update": None, "reason": "SOURCE_COOLDOWN",
                        "next_retry_at": min(self.cooldown[s] for s in ("cninfo", "sse", "szse"))}
        if not priority and same_input and self.state["batches"] >= 1:
            room = min(64, target_limit(self.state, "directories") - self.state["directories"])
            # A missing single-page directory needs a first page and a boundary check.
            if gaps and not proof_arrived and (room < 2 or all(
                    self.cooldown.get("cninfo", "") > self.now().isoformat()
                    and self.cooldown.get(MARKETS[gap["market"]][0], "") > self.now().isoformat()
                    for gap in gaps)):
                return {**previous, "round": {}, "reused_market_update": None,
                        "reason": "WAIT_FOR_WINDOW_CAPACITY_OR_SOURCE"}
        market_pending = (download_market and self.state.get("candidates")
                          and (previous.get("reused_market_update") or {}).get("state") != "COMPLETE")
        if (not recover_historical_gaps and not priority and same_discovery and not market_pending and not optional_due
                and self.state["batches"] >= 1 and previous.get("issues")
                and all(i["kind"] in {"DOCUMENT_FIELDS_PENDING", "MISSING_PDF_ROUTE", "RELATED_DOCUMENT_UNCONFIRMED"}
                        for i in previous["issues"]) and not previous.get("missing_windows")):
            return {**previous, "round": {}, "reused_market_update": None,
                    "reason": "WAIT_FOR_NEW_DISCLOSURE_OR_DATE"}
        midnight = self.now().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        before_target = self.state.get("quota_contract") == "TARGET_RESOURCES" and end < target
        if before_target:
            available = target_limit(self.state, "seconds") - AFTER_MIDNIGHT_SECONDS - self.state["seconds"]
            if available < 31:
                return {**previous, "state": "PARTIAL", "round": {}, "reused_market_update": None,
                        "reason": "WAIT_FOR_MIDNIGHT_WINDOWS", "next_retry_at": midnight.isoformat()}
            budget = min(budget, available)
        self.state["scope"] = scope
        self.state["end"] = end
        if recover_historical_gaps:
            self.state["historical_gap_recovery"] = {
                "requested_at": self.run_started.isoformat(), "previous": previous}
        started, reserve = self._start_batch(
            budget, keep_from=min(start, older), monotonic_deadline=monotonic_deadline)
        self.midnight_reserve = AFTER_MIDNIGHT_DIRECTORY_REQUESTS if before_target else 0
        complete, market_result = self._run(as_of, start, end, days, holding_start, priority, open_entries,
                                            download_market, pending_ranges)
        optional = self.earlier_result
        status = "COMPLETE" if complete and not self.issues else "PARTIAL"
        result = {"state": status, "target": target, "as_of": as_of, "start": start, "end": end,
                  "directories_complete": sum((m, day, day) in self.completed
                                              for m in MARKETS for day in days),
                  "directories_required": len(days)*2, "priority_codes": list(priority),
                  "directories_reused": sum(scope[0] in MARKETS for scope in self.reused_windows),
                  "missing_windows": [{"market": m, "date": day} for day in days for m in MARKETS
                                      if (m, day, day) not in self.completed],
                  "deep_read_codes": list(self.state["candidates"]),
                  "document_observation_ids": list(self.document_proofs.values()),
                  "round": self._finish_batch(started, reserve), "batches": self.state["batches"],
                  "issues": self.issues, "reused_market_update": market_result}
        if optional is not None:
            self.state["earlier_codes"] = optional.get("codes", [])
            transient = any(not (self.issues and i["kind"] == "CANDIDATE_DATA_PENDING")
                            and i["kind"] not in {"DOCUMENT_FIELDS_PENDING", "MISSING_PDF_ROUTE",
                            "RELATED_DOCUMENT_UNCONFIRMED"} for i in optional.get("issues", []))
            market_wait = download_market and (optional.get("market") or {}).get("state") != "COMPLETE"
            if ((optional["state"] == "PARTIAL" and (transient or market_wait))
                    or (optional.get("reason") == "PRIMARY_WORK_OR_BUDGET" and len(self.state.get("candidates", {})) < 8)):
                attempts = previous_optional.get("retries", 0) + 1 if same_input else 0
                optional["retries"] = attempts
                if attempts < 3:
                    optional["retry_at"] = (self.now() + timedelta(seconds=60 * 2**attempts)).isoformat()
            result["earlier_collection"] = optional
        if self.state.get("quota_contract"):
            pages = [{"scope": entry["scope"], "source": entry.get("source"),
                      "processed": len(entry["refs"]), "expected": entry.get("expected_pages")}
                     for entry in self.progress.values() if entry["refs"]]
            progress_key = digest([self.state["completed"], self.state["attachments"],
                                   self.state["candidates"], sorted(
                                       (key, part["refs"][-1], len(part["refs"]))
                                       for key, part in self.progress.items() if part["refs"]),
                                   result["document_observation_ids"]])
            advanced = progress_key != self.state.get("progress_key")
            self.state["progress_key"] = progress_key
            advanced = advanced and bool(self.round["directories"] or self.round["pdf_count"]
                                         or proof_arrived)
            if advanced:
                self.state["last_progress_at"] = self.now().isoformat()
            result.update(quota_contract="TARGET_RESOURCES", **resource_balance(self.state),
                          pages=pages[:64], progress_key=progress_key, advanced=advanced,
                          last_progress_at=self.state.get("last_progress_at"),
                          source_status={**previous.get("source_status", {}), **self.source_status},
                          source_cooldowns={s: t for s, t in self.cooldown.items()
                                            if t > self.now().isoformat()})
            if not advanced and self.issues:
                blocked = {i.get("kind") for i in self.issues}
                deterministic = {"DOCUMENT_FIELDS_PENDING", "MISSING_PDF_ROUTE", "RELATED_DOCUMENT_UNCONFIRMED"}
                if blocked <= deterministic and not result["missing_windows"]:
                    result["reason"] = "WAIT_FOR_NEW_DISCLOSURE_OR_DATE"
                elif result["source_cooldowns"]:
                    result["next_retry_at"] = min(result["source_cooldowns"].values())
                else:
                    result["next_retry_at"] = (self.now() + timedelta(seconds=60)).isoformat()
            if any(_waits_for_directory_reserve(i) for i in self.issues):
                issuers = self._pending_issuer_windows(result, start, end, holding_start, priority, open_entries)
                can_continue = advanced and self._grant_work(
                    result["missing_windows"], result, end, budget,
                    issuer_windows=issuers, directory_preview=True)
                if not can_continue:
                    until = midnight.isoformat()
                    cooldowns = result["source_cooldowns"]
                    codes = {gap["market"] for gap in result["missing_windows"]} | {scope[0] for scope in issuers}
                    waits = [min(cooldowns[s] for s in _directory_sources(code)) for code in codes
                             if all(s in cooldowns for s in _directory_sources(code))]
                    cooldown = min(waits, default=until)
                    if cooldown < until:
                        result.update(next_retry_at=cooldown, wait_reason="SOURCE_COOLDOWN")
                    else:
                        result.update(next_retry_at=until, wait_reason="WAIT_FOR_MIDNIGHT_WINDOWS")
        if recover_historical_gaps:
            result["historical_gap_recovery"] = True
        self.state["status"] = status
        self.state["discovery_identity"] = current_notices()
        self.state["document_identity"] = related_documents()
        self.state["issuer_window_bodies_checked"] = status == "COMPLETE"
        result["required_evidence"] = required_evidence(result, self.state, target, self.now())
        self.state["last_result"] = result
        self._save()
        emit_event("disclosure.collection", target_session=target, operation_id=digest(result),
                   session=as_of, state=status, batch_number=self.state["batches"],
                   progress_key=result.get("progress_key"), directories_required=result["directories_required"],
                   directories_complete=result["directories_complete"], missing_windows=result["missing_windows"],
                   observed_at=self.now().isoformat(),
                   **resource_balance(self.state))
        return result
