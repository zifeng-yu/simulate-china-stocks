"""Verify maintenance resumes a single zlib stream in new interpreter-compatible cursor state."""
import json
import random
import zlib

import pytest

from china_stock_sim.runtime.protection_inflate import advance


def consume(path, original_size, slice_bytes):
    states, plain, stored = [], bytearray(), bytearray()
    size = path.stat().st_size
    state = {}
    for _ in range(size + original_size + 3):
        state, chunk, data, charged, done = advance(path, state, compressed_size=size,
            logical_size=original_size, byte_budget=slice_bytes)
        assert charged == len(chunk) + len(data) <= slice_bytes
        plain.extend(chunk)
        stored.extend(data)
        states.append((state["point"]["plain"], state["point"]["bits"], state["last_replayed_bytes"]))
        if done:
            return bytes(plain), bytes(stored), states
        assert charged > 0
        state = json.loads(json.dumps(state))
    pytest.fail("stalled while scanning a compressed source")


@pytest.mark.parametrize("level,kind,step", [(0, "stored", 32771), (9, "huffman", 65531),
                                             (9, "single", 3071), (6, "empty", 1)])
def test_resumed_inflate_authenticates_original_and_stored_bytes(tmp_path, level, kind, step):
    randomizer = random.Random(592)
    parts = {"stored": lambda: randomizer.randbytes(125000), "single": lambda: b"abcxy" * 29000,
             "huffman": lambda: bytes(randomizer.choices(b"abcdef0123456789", k=700000)), "empty": lambda: b""}
    source = parts[kind]()
    path = tmp_path / "source"
    packed = zlib.compress(source, level)
    path.write_bytes(packed)
    plain, encoded, states = consume(path, len(source), step)
    assert plain == source and encoded == packed
    if kind == "huffman":
        assert max(stamp[0] for stamp in states) > 0
        assert any(bits > 0 for _, bits, _ in states)
    if kind == "single":
        assert any(replayed > 0 for _, _, replayed in states)


@pytest.mark.parametrize("damage", ["truncated", "checksum", "trailing", "length_understated", "length_overstated", "header"])
def test_compressed_evidence_requires_clean_end(tmp_path, damage):
    raw = b"2026 ledger evidence" * 550
    data = bytearray(zlib.compress(raw))
    size = len(raw)
    if damage == "truncated":
        del data[-6:]
    elif damage == "checksum":
        data[-1] ^= 128
    elif damage == "trailing":
        data.extend(b"trailing")
    elif damage == "length_understated":
        size -= 2
    elif damage == "length_overstated":
        size += 1
    else:
        data[0] = 0
    path = tmp_path / "source"
    path.write_bytes(data)
    with pytest.raises(ValueError, match="PROTECTION_COMPRESSED_OBJECT_INVALID"):
        consume(path, size, 79)
