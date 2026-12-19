"""Cross-source issuer reads and decision recovery on isolated observations."""
from datetime import datetime

import pytest
from test_strategy_four_application import ACCOUNT, CODE, NOW, D, N, env
from test_strategy_four_workflow import enable

from china_stock_sim.application.workflow import WorkflowApplication
from china_stock_sim.market.disclosure_collect import DisclosureCollector
from china_stock_sim.market.disclosure_store import DisclosureStore

assert env


def seal(repo, code, source, start, end, at, members):
    body = dict(code=code, date=end, start=start, source=source, source_rows=3,
                complete=True, member_ids=members, core_rows=len(members), available_at=at)
    return repo.put("disclosure_coverage", [body], {"provider": source, "fetched_at": at},
                    key_fields=["code", "date", "start"])[0]


@pytest.mark.parametrize("source", ["sse", "cninfo"])
def test_removed_member_not_revived_in_issuer_or_frozen_plan(env, source):
    settings, repo, market, book, clock = env
    c = DisclosureCollector(settings.root, clock=clock)
    report, = repo.select("disclosure", code=CODE, start=D, end=D)
    prior, = repo.select("disclosure", code=CODE, end="2026-10-22")
    daily = seal(repo, "SH", source, D, D, NOW, [])
    own = seal(repo, CODE, "cninfo", "2025-07-06", NOW[:10], NOW, [prior["id"]])
    assert not c._notices(D, D)
    assert not c._notices(D, NOW[:10], CODE)
    result = market.disclosures(code=CODE, start=D, end=NOW[:10], knowledge_cutoff=NOW, complete=True)
    assert result.ready and not result.data["notices"]
    assert {daily, own} <= set(result.observation_ids)
    assert report["id"] not in result.observation_ids
    assert repo.by_ids([report["id"]])[0]["id"] == report["id"]
    enable(settings)
    settings.raw["schedule"]["enabled"] = True
    settings.raw["market"]["enabled"] = False
    w = WorkflowApplication(settings, ledger=book, market=market, clock=clock, test_mode=True)
    w.run(scheduled=True)
    plan = book.get_plan(ACCOUNT, target_session=N)
    assert plan and plan["status"] == "EMPTY" and not plan["orders"]
    w.run(scheduled=True)
    assert book.get_plan_header(ACCOUNT, target_session=N)["plan_id"] == plan["plan_id"]


@pytest.mark.parametrize("change", ["same", "missing", "different", "revised", "linked", "ambiguous"])
def test_cross_source_requires_unique_verified_originals(tmp_path, monkeypatch, change):
    store = DisclosureStore(tmp_path)
    day = {"id": "day", "code": "SH", "provider": "cninfo", "session": D, "fetched_at": NOW,
           "payload": dict(start=D, source_rows=2, member_ids=["a"])}
    issuer = {**day, "code": CODE, "provider": "sse", "fetched_at": D+"T20:00:00+08:00",
              "payload": dict(day["payload"], member_ids=["b"])}
    rows = {k: dict(id=k, code=CODE, session=D, available_at=NOW,
                    payload=dict(code=CODE, date=D, title="更正公告", category="CORRECTION",
                                 document_id=k, published_at=D+"T00:00:00+08:00", publication_precision="DATE"))
            for k in ("a", "b", "c", "d")}
    if change == "revised":
        rows["a"]["payload"]["revises_observation_id"] = "prior"
    if change == "linked":
        rows["a"]["payload"]["explicit_related"] = ["prior"]
    if change == "ambiguous":
        day["payload"]["member_ids"].append("c")
        issuer["payload"]["member_ids"].append("d")
    docs = [dict(payload=dict(catalog_observation_id=k, document_id=k,
                 pdf={"_evidence_ref": {"sha256": ("b" if k == "a" and change == "different" else "a")*64}}))
            for k in rows if k != "a" or change != "missing"]
    monkeypatch.setattr(store.repo, "select", lambda *a, **kw: [day])
    monkeypatch.setattr(store.repo, "by_ids", lambda ids: [day if i == "day" else rows[i] for i in ids])
    monkeypatch.setattr(store, "documents", lambda *a, **kw: docs)
    assert store.issuer_current(issuer, datetime.fromisoformat(NOW)) == (change == "same")


def test_withdrawn_peer_does_not_erase_surviving_trade(env):
    from test_strategy_four_application import public_notice

    settings, repo, market, book, clock = env
    report, = repo.select("disclosure", code=CODE, start=D, end=D)
    prior, = repo.select("disclosure", code=CODE, end="2026-10-22")
    obsolete = public_notice(repo, D, "999", "FORECAST", net=999, recurring=200)
    before = "2026-11-22T19:59:59+08:00"
    seal(repo, "SH", "cninfo", D, D, NOW, [report["id"]])
    seal(repo, CODE, "cninfo", "2025-07-06", NOW[:10], NOW, [prior["id"], report["id"]])
    c = DisclosureCollector(settings.root, clock=clock)
    assert [x["id"] for x in c._notices(D, NOW[:10], CODE)] == [report["id"]]
    kw = dict(code=CODE, start=D, end=NOW[:10], complete=True)
    assert obsolete in market.disclosures(**kw, knowledge_cutoff=before).observation_ids
    current = market.disclosures(**kw, knowledge_cutoff=NOW)
    assert current.ready and obsolete not in current.observation_ids
    enable(settings)
    settings.raw["schedule"]["enabled"] = True
    settings.raw["market"]["enabled"] = False
    w = WorkflowApplication(settings, ledger=book, market=market, clock=clock, test_mode=True)
    w.run(scheduled=True)
    plan = book.get_plan(ACCOUNT, target_session=N)
    assert [x["code"] for x in plan["orders"]] == [CODE]
