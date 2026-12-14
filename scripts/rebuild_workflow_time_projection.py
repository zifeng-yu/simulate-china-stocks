"""Recalculate only explicitly selected, finished workflow timing projections from their original traces."""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import zlib
from contextlib import closing
from datetime import date
from pathlib import Path

from china_stock_sim.runtime.net_time import _CLOCK_BOUNDS_VERSION, _STORE, _db, _hash
from china_stock_sim.runtime.net_time_history import _lane
from china_stock_sim.runtime.recording import owned


def checked_update(root, day, identity, *, apply=False):
    if date.fromisoformat(day).isoformat() != day or not re.fullmatch("[a-f0-9]{32}", identity):
        raise ValueError("invalid invocation identity")
    db_path = owned(root, _STORE)
    source = owned(root, f"logs/runtime/{day}/{identity}.jsonl")
    if not db_path.is_file() or source.stat().st_size > 64_000_000:
        raise ValueError("existing bounded index and original receipt required")
    with closing(_db(root)) as conn:
        old = conn.execute(
            "select * from calls where identity=? and ended=1", (identity,)
        ).fetchone()
    if old is None:
        raise ValueError("complete indexed call not found")
    old_fields = [
        old[k]
        for k in (
            "identity",
            "start_us",
            "last_us",
            "ended",
            "lower_us",
            "upper_us",
            "scope",
            "ranges_sha",
        )
    ]
    if (
        old["summary_sha"] not in {_hash(old_fields), _hash([_CLOCK_BOUNDS_VERSION, *old_fields])}
        or hashlib.sha256(old["ranges"]).hexdigest() != old["ranges_sha"]
    ):
        raise ValueError("prior derived checksum mismatch")

    def file_stamp(st):
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns

    with source.open("rb") as stream:
        original_stamp = file_stamp(os.fstat(stream.fileno()))
        raw = stream.read(64_000_001)
    if file_stamp(source.stat()) != original_stamp:
        raise ValueError("original file changed while reading")
    if len(raw) > 64_000_000 or not raw.endswith(b"\n"):
        raise ValueError("incomplete original")
    rows = [json.loads(line) for line in raw.splitlines()]
    first, last = rows[0], rows[-1]
    if (
        first.get("invocation_id") != identity
        or first.get("net_timing_contract") != 1
        or first.get("net_clock", [None])[0] != old["start_us"]
        or last.get("net_clock", [None])[0] != old["last_us"]
    ):
        raise ValueError("original does not match the stored call")
    bands, mode, closed = _lane(rows, old["last_us"] + 1_000_000, (), False)
    if mode != "timed" or not closed:
        raise ValueError("continuous completed timing evidence required")
    decoder = zlib.decompressobj()
    decoded = decoder.decompress(old["ranges"], 8_000_001)
    if not decoder.eof or decoder.unused_data or len(decoded) > 8_000_000:
        raise ValueError("invalid prior projected intervals")
    original = json.loads(decoded)
    if len(original) != len(bands):
        raise ValueError("recorded boundaries differ")
    for prior, current in zip(original, bands):
        prior_mode, _, prior_owner = prior[4].partition("@")
        current_mode, _, current_owner = current[4].partition("@")
        if (
            prior[:2] != current[:2]
            or prior_owner != current_owner
            or prior_mode not in (current_mode, "unknown_clock")
        ):
            raise ValueError("recorded interval ownership, transport or other evidence changed")
    low = sum(b[2] for b in bands)
    high = sum(b[3] for b in bands)
    encoded = zlib.compress(json.dumps(bands, separators=(",", ":")).encode(), 1)
    digest = hashlib.sha256(encoded).hexdigest()
    new_fields = [identity, old["start_us"], old["last_us"], 1, low, high, old["scope"], digest]
    checksum = _hash([_CLOCK_BOUNDS_VERSION, *new_fields])
    state = "UNCHANGED" if checksum == old["summary_sha"] else "PREVIEW"
    if apply and state == "PREVIEW":
        # The schema, financial stores, and originals are outside this update.
        with (
            closing(
                sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True, timeout=0.5)
            ) as writer,
            writer,
        ):
            if file_stamp(source.stat()) != original_stamp:
                raise ValueError("original changed before update")
            rows_changed = writer.execute(
                "update calls set lower_us=?,upper_us=?,ranges_sha=?,summary_sha=?,ranges=? "
                "where identity=? and summary_sha=? and ended=1",
                (low, high, digest, checksum, encoded, identity, old["summary_sha"]),
            ).rowcount
            if rows_changed != 1:
                raise ValueError("projection changed concurrently")
        state = "UPDATED"
    return dict(
        invocation_id=identity,
        state=state,
        raw_sha256=hashlib.sha256(raw).hexdigest(),
        previous_us=old_fields[4:6],
        projected_us=[low, high],
        previous_summary_sha=old["summary_sha"],
        summary_sha=checksum,
        clock_bounds_version=_CLOCK_BOUNDS_VERSION,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--day", required=True)
    parser.add_argument("--invocation", action="append", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    for identity in dict.fromkeys(args.invocation):
        print(json.dumps(checked_update(args.root, args.day, identity, apply=args.apply)))


if __name__ == "__main__":
    main()
