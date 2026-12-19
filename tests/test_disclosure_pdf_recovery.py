from datetime import datetime, timedelta

import pytest

from china_stock_sim.market.disclosure_collect import DisclosureCollector, Paused, state_value
from china_stock_sim.market.disclosure_text import extract
from china_stock_sim.market.providers.disclosures import PDF_BYTES, DisclosureHTTPError
from china_stock_sim.market.providers.http import HTTPProviderError

ROUTE = {"provider": "cninfo", "path": "finalpage/2026-12-15/123.PDF", "document_id": "cn:123"}


def collector(root, now, transport):
    c = DisclosureCollector(root, transport=transport, clock=lambda: now[0], sleeper=lambda _: None)
    c.target_path = root / "data/state/disclosures/target.json"
    c.target_path.parent.mkdir(parents=True, exist_ok=True)
    c.state = state_value(c.target_path, {"attachments": {}, "seconds": 0, "batches": 0, "directories": 0,
                                        "pdf_count": 0, "pdf_bytes": 0})
    c.cutoff = now[0] + timedelta(hours=6)
    c._reset_run()
    c._load_cooldown()
    c._start_batch(240, keep_from="2026-12-10")
    return c


def test_large_attachment_restart_and_mirror(tmp_path):
    now = [datetime.fromisoformat("2026-12-15T20:00:00+08:00")]
    calls = []
    raw = b"%PDF-" + b"1" * 6493507

    def fetch(kind, params, timeout, *, max_bytes):
        calls.append(params["source"])
        assert 100 < timeout <= 150 and max_bytes == PDF_BYTES
        if params["source"] == "sse":
            raise DisclosureHTTPError(message="html", body_bytes=3872, transport_reason="PDF_FORMAT_INVALID")
        return raw, now[0].isoformat(), ""

    row = {"source": "sse", "attachment_path":
           "/disclosure/listedinfo/announcement/c/new/2026-12-15/a.pdf", "document_id": "sse:a"}
    for _ in range(2):
        c = collector(tmp_path, now, fetch)
        c._mirror_route = lambda row: ROUTE
        assert c._download_body(row)[0] == raw
        assert c._route_pdf(ROUTE)[0] == raw
        assert c.state["pdf_bytes"] == len(raw) + 3872
    assert calls == ["sse", "cninfo"]


def test_partial_timeout_retry_ceiling(tmp_path):
    now = [datetime.fromisoformat("2026-12-15T20:00:00+08:00")]

    def fail(*a, **kw):
        raise DisclosureHTTPError(message="stall", body_bytes=101, transport_reason="TIMEOUT",
                                  retryable=True)

    c = collector(tmp_path, now, fail)
    for _ in range(3):
        with pytest.raises(HTTPProviderError):
            c._route_pdf(ROUTE)
        with pytest.raises((Paused, HTTPProviderError)):
            c._route_pdf(ROUTE)
        now[0] += timedelta(minutes=5)
    with pytest.raises(HTTPProviderError, match="PDF_ROUTE_EXHAUSTED"):
        c._route_pdf(ROUTE)
    assert c.state["pdf_count"] == 3 and c.state["pdf_bytes"] == 303


def test_periods_are_not_earnings():
    given = "原分摊至2006—2022年度的累计影响金额统一调整计入2023年度。"
    text = given + "2023年度合并报表调整如下：本次更正对2024年财务报表数据无影响。"
    result = extract([text], "前期会计差错更正公告", "CORRECTION")
    info = result["financial_context"]["allocation_periods"]
    assert info["adjustment_year"] == "2023" and info["adjustment_tables"] == ["2023"]
    assert info["explicit_no_impact"] == ["2024"]
    assert not result["fields"] and not result["period_end"]
    conflict = extract([text + given.replace("2023", "2025")], "更正公告", "CORRECTION")
    assert "allocation_periods" not in conflict["financial_context"]


def test_ocr_is_review_only(tmp_path, monkeypatch):
    from china_stock_sim.market import disclosure_collect as mod
    from china_stock_sim.market.disclosure_text import _SourcePage

    now = [datetime.fromisoformat("2026-12-15T20:00:00+08:00")]
    c = collector(tmp_path, now, lambda *a, **kw: (b"%PDF-test", now[0].isoformat(), ""))
    c.parser = lambda raw, timeout: [""]
    # This test supplies both parsers, including the optional PDF capability.
    monkeypatch.setattr(mod, "find_spec", lambda name: object() if name == "pypdf" else None)
    monkeypatch.setattr(mod, "pdf_pages", c.parser)
    monkeypatch.setattr(mod, "scan_pages", lambda raw, timeout: [
        _SourcePage("本报告期归属于上市公司股东的净利润100万元", 1)])
    monkeypatch.setattr(c.repo, "by_ids", lambda ids: [])
    saved = []
    monkeypatch.setattr(c.store, "publish_document", lambda notice, data, *a, **kw:
                        saved.append(data) or "a" * 64)
    c._body({"id": "b" * 64, "available_at": now[0].isoformat(),
             "payload": {"code": "SH601666", "category": "CORRECTION", "source": "cninfo",
                         "document_id": ROUTE["document_id"], "attachment_path": ROUTE["path"],
                         "explicit_related": [], "title": "前期会计差错更正专项鉴证报告"}}, {})
    assert saved, c.issues
    assert saved[0]["ocr_review"]["pages"][0]["characters"] > 0
    assert not saved[0]["fields"] and saved[0]["period_end"] is None
    assert not saved[0].get("source_excerpt")
    assert c.issues[0]["evidence_reason"] == "OCR_REVIEW_REQUIRED"


def test_one_slot_left_exchange_open_timeout_still_funds_mirror(tmp_path):
    now = [datetime.fromisoformat("2026-12-15T20:00:00+08:00")]
    calls = []

    def fetch(kind, params, timeout, *, max_bytes):
        calls.append(params["source"])
        if params["source"] == "sse":
            raise DisclosureHTTPError(message="timeout", retryable=True, transport_phase="OPEN",
                                      transport_reason="SOCKET_TIMEOUT")
        assert max_bytes == PDF_BYTES
        return b"%PDF-x", now[0].isoformat(), ""

    c = collector(tmp_path, now, fetch)
    c.state.update(pdf_count=39, pdf_bytes=39 * 1024**2)
    work = {"issues": [{"scope": ["SH601666", "sse:a"], "kind": "DOCUMENT_PENDING"}]}
    assert c._grant_work([], work, "2026-12-15", 240)
    assert c.state["granted_limits"]["pdf_count"] == 41
    assert not c._grant_work([], work, "2026-12-15", 240)
    c._mirror_route = lambda row: ROUTE
    row = {"source": "sse", "attachment_path":
           "/disclosure/listedinfo/announcement/c/new/2026-12-15/a.pdf", "document_id": "sse:a"}
    assert c._download_body(row)[0] == b"%PDF-x"
    assert calls == ["sse", "cninfo"]
    assert c.round["pdf_bytes"] == c.round["pdf_received_bytes"] == 6
    assert c.state["pdf_count"] == 41
