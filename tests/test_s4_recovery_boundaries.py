"""Isolated S4 admission, quota, coverage and delivery regressions."""
from datetime import datetime
from types import SimpleNamespace

import pytest
from test_disclosure_pdf_recovery import ROUTE, collector
from test_strategy_four_application import ACCOUNT, CODE, NOW, D, N, app, env, execution
from test_strategy_four_workflow import enable, new_workflow

from china_stock_sim.application import workflow_strategy_four as stage
from china_stock_sim.market.disclosure_collect import DisclosureCollector, Paused
from china_stock_sim.market.disclosure_store import DisclosureStore
from china_stock_sim.market.providers.disclosures import PDF_BYTES, DisclosureHTTPError
from china_stock_sim.market.providers.http import HTTPProviderError

assert env and app and execution


@pytest.mark.parametrize("large", [False, True])
def test_partial_capacity_is_not_a_route_failure(tmp_path, large):
    now = [datetime.fromisoformat("2026-12-15T20:00:00+08:00")]
    def fetch(*args, max_bytes):
        if large or max_bytes < PDF_BYTES:
            raise DisclosureHTTPError(message="size", body_bytes=0, transport_reason="PDF_SIZE_LIMIT")
        return b"%PDF-1.7 ok", now[0].isoformat(), ""
    c = collector(tmp_path, now, fetch)
    for _ in range(3):
        c.round["pdf_bytes"] = 18*1024**2
        with pytest.raises(Paused, match="PDF_LIMIT"):
            c._route_pdf(ROUTE)
        assert not c.state["pdf_failures"]
    c.round["pdf_bytes"] = 0
    if large:
        with pytest.raises(HTTPProviderError, match="PDF_ROUTE_EXHAUSTED"):
            c._route_pdf(ROUTE)
    else:
        assert c._route_pdf(ROUTE)[0].startswith(b"%PDF")


@pytest.mark.parametrize("old,new", [("cninfo", "sse"), ("sse", "cninfo"), ("cninfo", "szse")])
def test_empty_switch_invalidates_only_prior_member(tmp_path, monkeypatch, old, new):
    s = DisclosureStore(tmp_path)
    code = "SZ000001" if new == "szse" else CODE
    payload = dict(start=D, source_rows=1, member_ids=["old"])
    issuer = dict(code=code, provider=old, session=D, payload=payload, fetched_at=D+"T18:30:00+08:00")
    newer = dict(session=D, provider=new, payload=dict(payload, member_ids=[]), fetched_at=NOW)
    monkeypatch.setattr(s.repo, "select", lambda *a, **k: [newer])
    monkeypatch.setattr(s.repo, "by_ids", lambda ids: [dict(id=i, session=D, code=code) for i in ids])
    assert not s.issuer_current(issuer, NOW)
    payload["member_ids"] = []
    assert s.issuer_current(issuer, NOW)


def test_proposed_recovery_preserves_original(env, app, execution, monkeypatch):
    _, _, _, book, _ = env
    with monkeypatch.context() as m:
        m.setattr(execution, "freeze", lambda *a, **kw: {"state": "INTERRUPTED"})
        assert app.publish(ACCOUNT, N, execution=execution)["state"] == "INTERRUPTED"
        proposal = book.get_strategy_decision(ACCOUNT, target_session=N)
        assert proposal["state"] == "PROPOSED"
        assert stage._reusable_binding(book, ACCOUNT, N)["state"] == "PROPOSED"
        app.publish(ACCOUNT, N, execution=execution)
        assert book.get_strategy_decision(ACCOUNT, target_session=N)["sequence"] == proposal["sequence"]
    assert book._mutate(ACCOUNT, "intervening-commit", {}, proposal["account_revision"], N,
                        lambda tx: {"reason": "isolated revision"}, financial=True)["state"] == "APPLIED"
    assert stage._reusable_binding(book, ACCOUNT, N) is None
    result = app.publish(ACCOUNT, N, execution=execution)
    assert result["state"] == "FROZEN", result
    final = book.get_strategy_decision(ACCOUNT, target_session=N)
    assert final["history"][:proposal["sequence"]] == proposal["history"]
    assert final["account_revision"] > proposal["account_revision"]
    assert app.publish(ACCOUNT, N, execution=execution)["plan_id"] == result["plan_id"]


@pytest.mark.parametrize("scope", [{"market": "SH"}, {"code": CODE}])
def test_bounded_full_disclosure_read(env, scope, monkeypatch):
    _, repo, market, _, _ = env
    source = {"provider": "cninfo", "fetched_at": NOW}
    rows = [dict(code=CODE, date=D, document_id=f"cn:{i}", source="cninfo", title="业绩预告",
                 category="FORECAST", published_at=D+"T00:00:00+08:00", publication_precision="DATE",
                 available_at=NOW, explicit_related=None, attachment_path=f"finalpage/{D}/{i}.pdf",
                 issuer_id="gssh0600491") for i in range(1000, 2001)]
    ids = repo.put("disclosure", rows, source, key_fields=["code", "document_id"])
    from test_strategy_four_application import complete
    complete(repo, next(iter(scope.values())), D, D, ids)
    kw = dict(start=D, end=D, knowledge_cutoff=NOW, limit=500, **scope)
    prior = market.disclosures(**kw)
    assert any(i["kind"] == "RESULT_LIMIT" for i in prior.issues)
    full = market.disclosures(**kw, complete=True)
    assert full.ready, full.issues
    assert set(ids) <= set(full.observation_ids)
    assert len({x["observation_id"] for x in full.data["notices"]}) == len(full.data["notices"])
    with pytest.raises(ValueError):
        market.disclosures(**dict(kw, limit=501))


@pytest.mark.parametrize("capture", [True, False])
def test_report_error_independent_of_capture(env, monkeypatch, capture):
    settings, _, book, w, _ = new_workflow(env, monkeypatch)
    enable(settings)
    monkeypatch.setattr(stage, "DisclosureCollector", DisclosureCollector)
    settings.raw["schedule"]["enabled"] = True
    def fail(*args, **kwargs):
        raise OSError("report unavailable")
    monkeypatch.setattr(w, "_pin_report", fail)
    if not capture:
        monkeypatch.setattr(book, "check_workflow_capture", lambda *a, **k: False)
    result = w.run(scheduled=True)
    assert bool(book.get_plan_header(ACCOUNT, target_session=N)) == capture, result
    assert any(r["step"] == ("pre-s4-report" if capture else "s4-protection") for r in result["steps"])


@pytest.mark.parametrize("size", [3, 5])
def test_policy_windows_and_optional_reserve(env, monkeypatch, size):
    settings, _, market, book, clock = env
    w = SimpleNamespace(ledger=book, market=market, clock=clock, root=settings.root,
                        _remaining=lambda: 40)
    monkeypatch.setattr(book, "get_account_policy", lambda *a: {"policy": {"parameters": {"discovery_sessions": size}}})
    assert stage._windows(w, ACCOUNT, D, N, clock()) == (size, "2026-11-18", "2026-11-16" if size == 5 else None)
    monkeypatch.setattr(DisclosureStore, "current_coverage", lambda *a, **k: None)
    monkeypatch.setattr(DisclosureCollector, "prewarm", lambda *a, **k: pytest.fail("reserve"))
    assert stage._supplement(w, "2026-11-18", "2026-11-16", clock(), 40)["reason"] == "DECISION_RESERVE"


def test_closed_day_supplement_has_own_budget(env, monkeypatch):
    from time import monotonic

    settings, _, market, book, clock = env
    w = SimpleNamespace(ledger=book, market=market, clock=clock, root=settings.root,
                        deadline=monotonic()+240, _remaining=lambda: 240)
    called = []
    def prewarm(self, **kw):
        called.append(kw)
        return {"state": "PARTIAL", "missing_windows": [{"market": "SH", "date": "2026-11-16"}]}
    monkeypatch.setattr(DisclosureCollector, "prewarm", prewarm)
    monkeypatch.setattr(DisclosureStore, "current_coverage", lambda *a, **k: None)
    result = stage._supplement(w, "2026-11-18", "2026-11-16", clock(), 240)
    assert result["state"] == "PARTIAL" and result["missing_windows"]
    assert called[0]["start"] == "2026-11-16" and called[0]["end"] == "2026-11-17"
    assert called[0]["budget_seconds"] == 45 and called[0]["monotonic_deadline"] < w.deadline


def test_missing_page_member_fails_closed(env, monkeypatch):
    _, _, market, _, _ = env
    store = DisclosureStore(market.repository.root)
    original = store.repo.by_ids
    def missing(ids, **kw):
        rows = original(ids, **kw)
        if rows and rows[0]["kind"] == "disclosure":
            return rows[1:]
        return rows
    monkeypatch.setattr(store.repo, "by_ids", missing)
    actual = store.query(code=CODE, start=D, end=D, cutoff=NOW, complete=True, limit=1)
    assert actual.state == "CORRUPT"
