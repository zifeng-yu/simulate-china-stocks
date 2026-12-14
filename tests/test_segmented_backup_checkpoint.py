import hashlib
import json

import pytest

from china_stock_sim.ledger import backup_progress_segments as parts
from china_stock_sim.ledger import backup_verification as verification


def test_interrupted_checkpoint_with_large_value_reuses_immutable_pages(tmp_path, monkeypatch):
    root = tmp_path.resolve() / ("a" * 64 + ".json")
    monkeypatch.setattr(verification, "MAX_PROGRESS_BYTES", 4096)
    progress = {
        "results": {str(i): {"s": "x" * 55} for i in range(15000)},
        "units": 15000,
        "long": "a" * 600000,
    }
    first = verification._write_checkpoint(root, progress, lambda: None)
    assert first["checkpoint_written_bytes"] == first["checkpoint_bytes"]
    assert first["checkpoint_parts"] == first["checkpoint_written_parts"] > 1
    before = root.read_bytes()
    assert len(before) < 1024
    assert verification._checkpoint_data(root, before) == progress
    old = set(parts.directory(root).glob("*.json"))
    progress["results"]["next"] = {"s": "extra"}

    def interrupt():
        raise OSError("injected before commit")

    with pytest.raises(OSError):
        verification._write_checkpoint(root, progress, interrupt)
    assert root.read_bytes() == before
    assert "next" not in verification._checkpoint_data(root, before)["results"]
    final = verification._write_checkpoint(root, progress, lambda: None)
    assert final["checkpoint_bytes"] > final["checkpoint_written_bytes"]
    assert final["checkpoint_digest"] == hashlib.sha256(root.read_bytes()).hexdigest()
    assert final["checkpoint_root_bytes"] == root.stat().st_size
    assert verification._checkpoint_data(root, root.read_bytes()) == progress
    assert len(set(parts.directory(root).glob("*.json")) - old) < 14
    with pytest.raises(verification.ProgressUnavailable):
        verification._checkpoint_data(root, before)


@pytest.mark.parametrize("mutation", ["missing", "tampered", "symlink", "different_owner"])
def test_segmented_progress_rejects_invalid_content(tmp_path, mutation):
    root = tmp_path.resolve() / ("a" * 64 + ".json")
    progress = {"units": 125, "results": {"s": "y" * 3521}}
    encoded = parts.save(root, progress, None)
    root.write_bytes(encoded)
    header = json.loads(encoded)
    page = parts.directory(root) / (header["manifest"]["top"] + ".json")
    if mutation == "missing":
        page.unlink()
    if mutation == "tampered":
        data = page.read_bytes()
        page.write_bytes(bytes([data[0] ^ 1]) + data[1:])
    if mutation == "symlink":
        target = tmp_path / "other"
        page.rename(target)
        page.symlink_to(target)
    if mutation == "different_owner":
        header["manifest"]["owner"] = "f" * 64
        header["sha256"] = hashlib.sha256(parts.encoded(header["manifest"])).hexdigest()
        encoded = parts.encoded(header)
        root.write_bytes(encoded)
    with pytest.raises(verification.InvalidProgress):
        verification._checkpoint_data(root, encoded)


def test_identical_referenced_values_do_not_alias_on_resume(tmp_path):
    root = tmp_path.resolve() / ("2" * 64 + ".json")
    root.write_bytes(parts.save(root, {"one": [{}], "two": [{}]}, None))
    raw = root.read_bytes()
    declared = json.loads(raw)["manifest"]["page_bytes"]
    with pytest.raises(verification.InvalidProgress):
        verification._checkpoint_data(root, raw, byte_budget=len(raw) + declared)
    restored = verification._checkpoint_data(root, raw)
    restored["two"].append(0)
    assert restored["one"] == [{}]


def test_archive_unit_raw_bytes_reused_without_sharing_mutations(tmp_path, monkeypatch):
    from china_stock_sim.ledger import decision_evidence as proofs
    from china_stock_sim.ledger.evidence import document
    from china_stock_sim.ledger.kernel import LedgerError

    root = tmp_path.resolve()
    reference = document(root, "frozen", {"body": "abcdefgh" * 1024, "nested": {"value": 42}})
    reads = []
    lower = proofs.read_document_bytes

    def count(*a, **kw):
        reads.append(True)
        return lower(*a, **kw)

    monkeypatch.setattr(proofs, "_MAX_CACHE_BYTES", 20000)
    monkeypatch.setattr(proofs, "read_document_bytes", count)
    with proofs.archive_unit_files(root) as closures:
        first, _ = proofs.read_business_document(root, reference)
        first["nested"]["value"] = 88
        second, _ = proofs.read_business_document(root, reference)
        assert second["nested"]["value"] == 42
        assert reads == [True] and reference["path"] in closures
    with proofs.archive_unit_files(root):
        proofs.read_business_document(root, reference)
        assert len(reads) == 2
        path = root / reference["path"]
        raw = path.read_bytes()
        path.write_bytes(raw.replace(b'"value":42', b'"value":52'))
        from china_stock_sim.ledger.kernel import EvidenceChanged

        with pytest.raises((LedgerError, EvidenceChanged)):
            proofs.read_business_document(root, reference)


def test_long_measured_unit_gets_one_opportunity_without_crossing_business_horizon(tmp_path):
    from time import monotonic

    def attempt(hard_span, ordinary_span=117):
        start = monotonic()
        work = verification.Progress(tmp_path, 'yield-example', start + 117, {'root': str(tmp_path)}, start)
        work.last_unit_cost['core:measured'] = 121
        with verification.first_unit_window(ordinary_span, start + hard_span):
            if hard_span < 121 or ordinary_span > 121:
                with pytest.raises(verification.Paused):
                    work.unit('measured:first', lambda: True)
                assert work.units_this_call == 0
                assert work.summary()['required_unit_ms'] == 121000
            else:
                assert work.unit('measured:first', lambda: True)
                assert work.summary()['extended_first_unit']
                work.last_unit_cost['core:measured'] = 121
                with pytest.raises(verification.Paused):
                    work.unit('measured:second', lambda: True)
                assert work.units_this_call == 1

    attempt(8)
    attempt(180)
    attempt(180, ordinary_span=150)


@pytest.mark.parametrize(("monotonic_elapsed","wall_elapsed","hard_seconds","should_start"), [
    (3, 75, 55, False),     # sleep carried a 55-second financial window past its boundary
    (70, -60, 55, False),   # a backward wall adjustment cannot extend the invocation's deadline
    (50, 55, 55, False),    # the boundary itself is closed, including a retry owed to a peer
    (20, 50, 55, True),     # first genuine work can still start inside both hard bounds
    (65, 75, None, True),   # a soft-only replay may admit the first indivisible unit
])
def test_first_unknown_unit_checks_hard_boundary_after_header_replay(
        tmp_path, monkeypatch, monotonic_elapsed, wall_elapsed, hard_seconds, should_start):
    from contextlib import nullcontext

    start=1000.0
    monkeypatch.setattr(verification,'monotonic',lambda:start+monotonic_elapsed)
    monkeypatch.setattr(verification,'wall_time',lambda:3000+wall_elapsed)
    work=verification.Progress(tmp_path, 'wake-example', start+40, {'root':str(tmp_path)}, start,3000)
    window=(verification.first_unit_window(117,start+hard_seconds) if hard_seconds is not None else nullcontext())
    entered=[]
    with window:
        if should_start:
            assert work.unit('unknown:first',lambda:entered.append(True) or True)
        else:
            with pytest.raises(verification.Paused):
                work.unit('unknown:first',lambda:entered.append(True) or True)
    assert bool(entered)==should_start
