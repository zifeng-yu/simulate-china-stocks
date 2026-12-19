"""Candidate prices must not wait for interpretation of the main issuer's PDF."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from china_stock_sim.market.contracts import DataResult
from china_stock_sim.market.disclosure_collect import DisclosureCollector

DAY = "2026-11-20"
MAIN = "SH600001"
EARLY = "SZ002001"


def scenario(tmp_path, monkeypatch, *, stale=False, held=False, fail_market=False):
    clock = datetime.fromisoformat("2026-11-20T21:00:00+08:00")
    c = DisclosureCollector(tmp_path, clock=lambda: clock)
    c._reset_run()
    c.run_started = clock
    c.cutoff = clock + timedelta(hours=1)
    c.earlier_start = "2026-11-17"
    c.target_path = c.state_dir/"target.json"
    events = []
    primary = dict(id="main", payload=dict(category="REPORT", code=MAIN, document_id="main"))
    def sealed(scope, *args):
        c.completed[scope] = "sealed"
    monkeypatch.setattr(c, "_try_window", sealed)
    monkeypatch.setattr(c, "_bodies", lambda *a: None)
    monkeypatch.setattr(c, "_notices", lambda *a: [primary])
    monkeypatch.setattr(c.repo, "by_ids", lambda ids: [primary])
    monkeypatch.setattr(c.store, "documents", lambda *a, **kw: [])
    def directory(**kw):
        rows = [] if kw["market"] == "SH" else [dict(code=EARLY, category="REPORT",
                observation_id="early", published_at="2026-11-17", document_id="early")]
        return DataResult("READY", {"notices": rows}, observation_ids=("early",))
    def update(request, **kw):
        events.append((request.candidates, kw["max_requests"]))
        kw["before_provider_request"]()
        if fail_market and MAIN in request.candidates:
            raise OSError("main provider unavailable")
        return dict(state="COMPLETE", requests_this_run=1, job_id="fixture")
    def prices(code, *a, **kw):
        day = "2026-11-19" if stale and code == EARLY else DAY
        return DataResult("READY", [dict(code=code,date=day)], observation_ids=("price",))
    def failed_pdf(code, *a, **kw):
        events.append(code)
        assert code == MAIN
        c.issues.append(dict(kind="DOCUMENT_FIELDS_PENDING", scope=[code, "pdf"]))
    c.market = SimpleNamespace(disclosures=directory, update=update, prices=prices)
    monkeypatch.setattr(c, "_issuer_and_candidate", failed_pdf)
    def run():
        return c._collect(DAY, "2026-11-23", DAY, DAY, [DAY], "2026-11-10", DAY,
                          ("SH600003",) if held else (), (), 240, True, ())
    return c, events, run


@pytest.mark.parametrize("held,fail_market", [(False, False), (True, False), (False, True)])
def test_prices_before_broken_pdf_and_bounded_charges(tmp_path, monkeypatch, held, fail_market):
    c, events, run = scenario(tmp_path, monkeypatch, held=held, fail_market=fail_market)
    result = run()
    assert events == [((MAIN,), 32 if held else 28), ((EARLY,), 31), MAIN]
    assert result["state"] == "PARTIAL"
    assert any(i["kind"] == "DOCUMENT_FIELDS_PENDING" for i in result["issues"])
    assert result["earlier_collection"]["missing_bars"] == []
    assert result["earlier_collection"]["market"]["state"] == "COMPLETE"
    assert c.state["market_requests"] == 2


def test_successful_job_with_stale_bar_resumes_despite_main_error(tmp_path, monkeypatch):
    c, events, run = scenario(tmp_path, monkeypatch, stale=True)
    result = run()
    assert result["earlier_collection"]["missing_bars"] == [EARLY]
    assert result["earlier_collection"]["retry_at"]
    cached = run()
    assert cached["round"] == {} and cached["earlier_collection"]["requests"] == 0
    assert len(events) == 3
    c.clock = lambda: datetime.fromisoformat("2026-11-20T21:01:02+08:00")
    c.issues.clear()
    run()
    assert len(events) == 6
