"""A feed switch may replace a directory identity, never supply a missing PDF."""

from types import SimpleNamespace

import pytest

from china_stock_sim.market.disclosure_store import DisclosureStore, _issuer_contains_pairs


def directory(source):
    return dict(id=source, provider=source, code="SH600001", available_at="2026-12-15T20:00:00+08:00",
                payload=dict(start="2025-07-29", date="2026-12-15", complete=True, source_rows=2,
                             core_rows=2, member_ids=[source+"0", source+"1"]))


def records():
    return [dict(code="SH600001", date="2026-04-30", category="CORRECTION", source=source,
                 title="更正公告"+str(i), published_at="2026-04-30T00:00:00+08:00",
                 publication_precision="DATE", observation_id=source+str(i), document=None,
                 possible_same_announcement=str(i), attachment_path=source+str(i)+".pdf")
            for source in ("cninfo", "sse") for i in range(2)]


def project(tmp_path, rows, active, peer):
    proof = []
    store = DisclosureStore(tmp_path)
    store.repo = SimpleNamespace(select=lambda *a, **k: [active, peer], by_ids=lambda ids: [peer])
    selected = store._historical_directory_rows(rows, "2026-12-15T23:40:00+08:00", proof, active)
    return selected, proof


@pytest.mark.parametrize("source", ["sse", "cninfo"])
def test_switch_keeps_correct_directory_and_peer_proof(tmp_path, source):
    active = directory(source)
    peer = directory("sse" if source == "cninfo" else "cninfo")
    rows = records()
    pairs = {"a": (rows[0], rows[2]), "b": (rows[1], rows[3])}
    assert _issuer_contains_pairs(active, pairs)
    selected, proof = project(tmp_path, rows, active, peer)
    assert len(selected) == 2 and all(r["source"] == source for r in selected)
    assert {r["directory_alias"]["observation_id"] for r in selected} == set(peer["payload"]["member_ids"])
    assert proof == [peer["id"]]
    assert all(r["document"] is None for r in selected)
    active["payload"]["member_ids"].append(peer["payload"]["member_ids"][0])
    assert not _issuer_contains_pairs(active, pairs)


@pytest.mark.parametrize("mutation", [
    {"title": "不同公告"}, {"explicit_related": ["other"]}, {"published_at": "2026-04-30T11:00:00+08:00"},
    {"revises_observation_id": "prior"}, {"attachment_path": None}, {"category": "RISK"},
])
def test_directory_difference_preserves_conflict(tmp_path, mutation):
    rows = records()
    rows[0].update(mutation)
    assert project(tmp_path, rows, directory("sse"), directory("cninfo")) == (rows, [])


def test_current_and_document_backed_rows_remain_separate(tmp_path):
    rows = records()
    for i in (0, 2):
        rows[i].update(date="2026-12-15", published_at="2026-12-15T00:00:00+08:00")
    rows[3]["document"] = {"fields": {}}
    assert project(tmp_path, rows, directory("sse"), directory("cninfo")) == (rows, [])


def test_incomplete_or_ambiguous_counterpart(tmp_path):
    active, peer = directory("sse"), directory("cninfo")
    rows = records()
    peer["payload"]["complete"] = False
    assert project(tmp_path, rows, active, peer) == (rows, [])
    peer["payload"]["complete"] = True
    rows[1]["title"] = rows[0]["title"]
    assert project(tmp_path, rows, active, peer) == (rows, [])


@pytest.mark.parametrize("source", ["cninfo", "sse"])
@pytest.mark.parametrize("changed", [False, True])
def test_retired_metadata_only_checks_overlap(tmp_path, source, changed):
    active = directory(source)
    peer = directory("sse" if source == "cninfo" else "cninfo")
    rows = records()
    for view in (active, peer):
        view["payload"].update(source_rows=3, core_rows=3)
        view["payload"]["member_ids"].append(view["provider"]+"2")
    recent = dict(rows[0], date="2026-12-15", published_at="2026-12-15T00:00:00+08:00",
                  source=source, title="近期更正", observation_id=source+"2", possible_same_announcement=None)
    rows.append(recent)
    old = dict(kind="disclosure", id=peer["provider"]+"2", code=active["code"], session=recent["date"],
               available_at=peer["available_at"], payload=dict(recent, source=peer["provider"]))
    if changed:
        old["payload"]["title"] = "其他更正"
    store = DisclosureStore(tmp_path)
    store.repo = SimpleNamespace(select=lambda *a, **k: [active, peer],
                                 by_ids=lambda ids: [peer if i == peer["id"] else old for i in ids])
    proof = []
    selected = store._historical_directory_rows(rows, "2026-12-15T23:40:00+08:00", proof, active)
    assert old["id"] not in {r["observation_id"] for r in selected}
    # A later-day mismatch must not invalidate an exact older date.
    assert {r["observation_id"] for r in selected} == set(active["payload"]["member_ids"])
    assert proof == [peer["id"], old["id"]]


def test_partial_overlap_preserves_bad_day_and_incoming_links(tmp_path):
    rows = records()
    for i in (0, 2):
        rows[i].update(date="2026-03-01", published_at="2026-03-01T00:00:00+08:00")
    rows[1]["title"] = "不同的公告"
    active, peer = directory("sse"), directory("cninfo")
    selected, proof = project(tmp_path, rows, active, peer)
    assert {r["observation_id"] for r in selected} == {"sse0", "sse1", "cninfo1"}
    assert proof == ["cninfo"]
    rows[1]["explicit_related"] = ["cninfo0"]
    assert project(tmp_path, rows, active, peer) == (rows, [])
