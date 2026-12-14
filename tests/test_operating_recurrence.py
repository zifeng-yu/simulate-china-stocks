"""Future-session regressions for the December cash, disclosure and delivery incidents."""

import hashlib
import json
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace

import pytest

from china_stock_sim.application.workflow import _unfinished_pool
from china_stock_sim.ledger.statement_inputs import observation_proposal_change_only
from china_stock_sim.market.disclosure_catalog import classify
from china_stock_sim.market.disclosure_collect import DisclosureCollector
from china_stock_sim.market.disclosure_store import DisclosureStore
from china_stock_sim.runtime import protection


@pytest.mark.parametrize(
    "subject,expected",
    [
        ("示例科技：年度报告信息披露重大差错责任追究制度（2031年8月修订）", "OTHER"),
        ("示例科技：审计委员会年报工作规程（2031年8月修订）", "OTHER"),
        ("示例科技：独立董事年报工作制度（2031年8月修订）", "OTHER"),
        ("示例科技：独立董事年报工作制度修订及前期会计差错更正", "CORRECTION"),
        ("年度报告更正公告：独立董事年报工作制度（2031年8月修订）", "CORRECTION"),
    ],
)
def test_governance_subject_is_not_a_financial_correction(subject, expected):
    assert classify(subject) == expected


@pytest.mark.parametrize(
    "fault", [None, "different_pdf", "same_source", "stale", "different_fact", "ambiguous"]
)
def test_independently_fetched_identical_issuer_document_can_share_current_attestation(fault):
    row = dict(
        code="SH600001",
        date="2031-12-04",
        title="示例科技：前期会计差错更正",
        category="CORRECTION",
        source="sse",
        document_id="exchange-id",
    )
    other = {**row, "source": "cninfo", "document_id": "issuer-id"}
    if fault == "same_source":
        other["source"] = "sse"
    fact = {"issuer_code": "600001", "signed_on": row["date"]}
    historical = {"attestation_ref": "verified-attestation", "years": ["2028", "2029"]}
    staged = {
        "blob": {"_evidence_ref": {"sha256": "a" * 64}},
        "attachment": {"provider": row["source"], "document_id": row["document_id"]},
    }
    source = {
        "id": "doc",
        "payload": {
            "pdf": staged["blob"] if fault != "different_pdf" else {},
            "catalog_observation_id": "peer",
            "attachment_source": {"provider": other["source"], "document_id": other["document_id"]},
            "financial_context": {
                "historical_only": historical,
                "cost_reclassification": {} if fault == "different_fact" else fact,
            },
        },
    }
    collector = object.__new__(DisclosureCollector)
    collector.clock = lambda: datetime.fromisoformat("2031-12-04T19:00:00+08:00")
    collector.store = SimpleNamespace(
        documents=lambda *a, **k: [source] * (2 if fault == "ambiguous" else 1),
        attestation_current=lambda *a: fault != "stale",
    )
    collector.repo = SimpleNamespace(
        by_ids=lambda ids: [{"payload": other}] if ids == ["peer"] else [source]
    )
    assert collector._verified_peer_attestation({"payload": row}, staged, fact) == (
        None if fault else historical
    )


def test_isolated_archive_reference_never_excepts_another_owner_or_a_real_file(tmp_path):
    target = "data/backups/runtime/2031-01-01/" + "a" * 64 + ".tar.gz"
    raw = json.dumps({"isolated_failure": target}).encode()
    sha = hashlib.sha256(raw).hexdigest()
    source = tmp_path / protection.audit_archive.DIRECTORY / (sha + ".evidence")
    source.parent.mkdir(parents=True)
    source.write_bytes(raw)
    config = tmp_path / "configs/runtime-evidence-scope.local.toml"
    config.parent.mkdir()
    config.write_text(f'[isolated_archive_references]\n{sha} = "{target}"\n')
    assert protection.protection_inventory(tmp_path)["state"] == "READY"
    observed = tmp_path / target
    observed.parent.mkdir(parents=True)
    observed.write_bytes(b"real object")
    assert protection.protection_inventory(tmp_path)["protected_references"][0]["path"] == target
    observed.unlink()
    assert protection.protection_inventory(tmp_path)["state"] == "WAITING"
    other = tmp_path / "logs/real.json"
    other.parent.mkdir(exist_ok=True)
    other.write_bytes(raw)
    assert protection.protection_inventory(tmp_path)["state"] == "WAITING"


@pytest.mark.parametrize(
    "fault", [None, "second_match", "wrong_path", "old_proof", "wrong_issuer", "wrong_bytes"]
)
def test_recovered_exchange_attachment_keeps_its_unique_official_mirror_and_cpa_proof(fault):
    row = dict(
        code="SZ000001",
        date="2031-12-04",
        title="示例科技：前期会计差错更正",
        category="CORRECTION",
        source="szse",
        document_id="exchange",
    )
    peer = dict(row, source="cninfo", document_id="cn:1", attachment_path="issuer.pdf")
    now = datetime.fromisoformat("2031-12-04T20:00:00+08:00")
    coverage = {
        "id": "coverage",
        "provider": "cninfo",
        "raw_ref": "source-page",
        "available_at": now.isoformat(),
        "payload": {"member_ids": ["peer", "second"] if fault == "second_match" else ["peer"]},
    }
    attachment = {"provider": "cninfo", "document_id": "cn:1", "path": "issuer.pdf"}
    staged = {
        "blob": {"_evidence_ref": {"sha256": "a" * 64}},
        "attachment": {
            **attachment,
            "match_ref": "old" if fault == "old_proof" else "source-page",
            "match_available_at": now.isoformat(),
        },
    }
    if fault == "wrong_path":
        staged["attachment"]["path"] = "different.pdf"
    fact = {"issuer_code": "000001"}
    attestation = {"attestation_ref": "cpa-proof", "coverage_ref": "source-page"}
    doc = {
        "id": "doc",
        "payload": {
            "pdf": staged["blob"] if fault != "wrong_bytes" else {},
            "attachment_source": attachment,
            "catalog_observation_id": "peer",
            "financial_context": {"historical_only": attestation, "cost_reclassification": fact},
        },
    }
    catalog = {
        "id": "peer",
        "provider": "cninfo",
        "payload": peer if fault != "wrong_issuer" else {**peer, "code": "SZ000002"},
    }
    records = {
        "peer": catalog,
        "second": {**catalog, "id": "second"},
        "doc": doc,
        "coverage": coverage,
    }
    collector = object.__new__(DisclosureCollector)
    collector.clock = lambda: now
    collector.repo = SimpleNamespace(by_ids=lambda ids: [records[i] for i in ids])
    collector.store = SimpleNamespace(
        current_coverage=lambda *a: coverage,
        documents=lambda *a, **k: [doc],
        attestation_current=lambda *a: True,
    )
    assert collector._verified_peer_attestation({"payload": row}, staged, fact) == (
        None if fault else attestation
    )


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "record_day",
        "already_announced",
        "other_amount",
        "case",
        "different_tax",
        "coverage",
        "ambiguous",
        "another_change",
    ],
)
def test_history_reuse_only_before_future_ordinary_implementation(fault):
    terms = dict(
        cash_per_share="0.25",
        bonus_per_share="0",
        capital_per_share="0",
        record_date=None,
        ex_date=None,
        payment_date=None,
        share_listing_date=None,
    )
    old = dict(
        terms,
        code="SH600001",
        proposal_date="2031-01-01",
        published_date="2031-01-01",
        kind="DISTRIBUTION",
        provider="source",
        event_id="proposal",
        terms_ready=True,
        tax_facts={"basis": "known"},
        tax_conflicts=[],
        conflicts=[],
        status="PROPOSED",
        unknown_fields=["record_date", "ex_date", "payment_date", "share_listing_date"],
        evidence=[dict(provider="source", event_id="source-proposal", terms=dict(terms))],
    )
    new = deepcopy(old)
    new.update(
        event_id="implementation",
        status="IMPLEMENTED",
        published_date="2031-02-04",
        record_date="2031-02-06",
        ex_date="2031-02-07",
        unknown_fields=["payment_date", "share_listing_date"],
    )
    new["evidence"][0]["terms"].update(record_date=new["record_date"], ex_date=new["ex_date"])
    if fault == "different_tax":
        new["tax_facts"]["basis"] = "unknown"
    if fault == "other_amount":
        new["cash_per_share"] = "0.26"
    earlier, latest = [old], [new]
    if fault in {"ambiguous", "another_change"}:
        other = {
            **old,
            "event_id": "other",
            "proposal_date": old["proposal_date"] if fault == "ambiguous" else "2031-01-02",
        }
        earlier.append(other)
        latest.append({**other, "cash_per_share": "0.5"} if fault == "another_change" else other)
    day = {"record_day": new["record_date"], "already_announced": new["published_date"]}.get(
        fault, "2031-02-01"
    )

    def packet(data):
        return {"state": "READY", "issues": [], "data": data}

    assert observation_proposal_change_only(
        packet(earlier),
        packet(latest),
        day,
        ("2031-01-01", {old["code"]} if fault == "case" else set(), ()),
        coverage=lambda: fault != "coverage",
    ) is (fault is None)


def test_pool_slice_uses_real_missing_codes_not_a_global_completion_gate():
    receipt = {
        "state": "PARTIAL",
        "request_counts": {"budget_paused": 2, "succeeded": 5},
        "request": {"candidates": ["A", "B"]},
        "collection": {
            "securities": [
                {"code": "A", "prices": "READY", "event_coverage": "READY"},
                {"code": "B", "prices": "PARTIAL", "event_coverage": "WAITING_DATA"},
                {"code": "unrelated", "prices": "PARTIAL"},
            ]
        },
    }
    assert _unfinished_pool(receipt) == {"B"}
    assert not _unfinished_pool({**receipt, "next_retry_at": "2031-12-04T20:00:00+08:00"})
    assert not _unfinished_pool({**receipt, "request_counts": {"budget_paused": 9, "succeeded": 0}})


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "changed_bytes",
        "ambiguous_members",
        "explicit_link",
        "stale_coverage",
        "no_attestation",
    ],
)
def test_historical_correction_keeps_the_sealed_discovery_member(fault):
    doc = {
        "financial_context": {
            "issuer_security_code": "600001",
            "cost_reclassification": {"issuer_code": "600001"},
            "historical_only": {"attestation_ref": "cpa", "coverage_ref": "coverage"},
        },
        "pdf": {"_evidence_ref": {"sha256": "a" * 64}},
        "fields": {},
        "source_excerpt": "same issuer original",
    }
    base = {
        "code": "SH600001",
        "category": "CORRECTION",
        "date": "2031-12-04",
        "possible_same_announcement": "group",
    }
    primary = {
        **base,
        "source": "cninfo",
        "document": doc,
        "observation_id": "original",
        "document_id": "cn:1",
    }
    extra = {
        **base,
        "source": "sse",
        "document": deepcopy(doc),
        "observation_id": "mirror",
        "document_id": "sse:second",
    }
    directory = {
        "provider": "cninfo",
        "raw_ref": "coverage",
        "id": "sealed-market",
        "payload": {
            "member_ids": ["original", "mirror"] if fault == "ambiguous_members" else ["original"]
        },
    }
    if fault == "changed_bytes":
        extra["document"]["pdf"]["_evidence_ref"]["sha256"] = "b" * 64
    elif fault == "explicit_link":
        extra["explicit_related"] = ["third"]
    elif fault == "no_attestation":
        doc["financial_context"].pop("historical_only")
    elif fault == "stale_coverage":
        directory["raw_ref"] = "later-coverage"
    store = object.__new__(DisclosureStore)
    store.current_coverage = lambda *args: directory
    store.repo = SimpleNamespace(by_ids=lambda ids: [directory])
    proofs = ["original", "mirror"]
    result = store._canonical_attested_notices([extra, primary], None, proofs)
    if fault:
        assert result == [extra, primary] and proofs == ["original", "mirror"]
    else:
        assert (
            result == [primary]
            and primary["confirmed_catalog_aliases"][0]["observation_id"] == "mirror"
        )
        assert proofs == ["original", "mirror", "sealed-market"]
