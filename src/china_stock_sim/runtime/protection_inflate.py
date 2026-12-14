"""Read authenticated zlib audit objects incrementally across maintenance invocations.

A restart point is a DEFLATE block boundary, its unused input bits and its last 32 KiB
of output. Stopping inside a block replays only that block's prefix on the next call.
The caller binds the cursor to the object identity and verifies both final SHA-256s.
"""
import base64
import ctypes as c
import ctypes.util
import zlib
from functools import lru_cache

CHUNK = 64 * 1024
WINDOW = 32768
Z_BLOCK = 5


class _Stream(c.Structure):
    _fields_ = [
        ("next_in", c.c_void_p), ("avail_in", c.c_uint), ("total_in", c.c_ulong),
        ("next_out", c.c_void_p), ("avail_out", c.c_uint), ("total_out", c.c_ulong),
        ("msg", c.c_char_p), ("state", c.c_void_p), ("zalloc", c.c_void_p),
        ("zfree", c.c_void_p), ("opaque", c.c_void_p), ("data_type", c.c_int),
        ("adler", c.c_ulong), ("reserved", c.c_ulong),
    ]


@lru_cache(maxsize=1)
def _library():
    name = ctypes.util.find_library("z")
    if not name:
        raise ValueError("PROTECTION_ZLIB_UNAVAILABLE")
    lib = c.CDLL(name)
    lib.zlibVersion.restype = c.c_char_p
    stream = c.POINTER(_Stream)
    for fn, types in (
        ("inflateInit2_", [stream, c.c_int, c.c_char_p, c.c_int]),
        ("inflatePrime", [stream, c.c_int, c.c_int]),
        ("inflateSetDictionary", [stream, c.c_void_p, c.c_uint]),
        ("inflate", [stream, c.c_int]),
        ("inflateEnd", [stream]),
    ):
        getattr(lib, fn).argtypes = types
        getattr(lib, fn).restype = c.c_int
    return lib


def _require(condition):
    if not condition:
        raise ValueError("PROTECTION_COMPRESSED_OBJECT_INVALID")


def _inflate(source, state, stored_size, logical_size, allowance):
    point = state["point"]
    start, skip = point["plain"], state["offset"] - point["plain"]
    bits, at = point["bits"], point["stored"]
    history = base64.b64decode(point["dictionary"], validate=True)
    _require(0 <= start <= state["offset"] <= logical_size and 0 <= bits <= 7
             and 2 <= at <= stored_size - 4 and len(history) == min(start, WINDOW))
    lib = _library()
    machine = _Stream()
    ref = c.byref(machine)
    _require(lib.inflateInit2_(ref, -15, lib.zlibVersion(), c.sizeof(machine)) == 0)
    output = bytearray()
    produced = start
    try:
        source.seek(at - int(bool(bits)))
        if bits:
            last = source.read(1)
            _require(len(last) == 1 and lib.inflatePrime(ref, bits, last[0] >> (8 - bits)) == 0)
        if history:
            _require(lib.inflateSetDictionary(ref, history, len(history)) == 0)
        while skip or len(output) < allowance or produced == logical_size:
            # At the declared final offset, allow one byte to prove actual end or reject overflow.
            need = skip or (allowance - len(output)) or 1
            capacity = min(CHUNK, max(1, need))
            block = c.create_string_buffer(capacity)
            if not machine.avail_in:
                data = source.read(min(CHUNK, max(0, stored_size - 4 - source.tell())))
                in_buffer = c.create_string_buffer(data)
                machine.next_in = c.addressof(in_buffer)
                machine.avail_in = len(data)
            machine.next_out = c.addressof(block)
            machine.avail_out = capacity
            before = machine.avail_in
            result = lib.inflate(ref, Z_BLOCK)
            _require(result in (0, 1))
            new = block.raw[:capacity - machine.avail_out]
            produced += len(new)
            _require(produced <= logical_size)
            history = (history + new)[-WINDOW:]
            if skip:
                skip -= len(new)
            else:
                output.extend(new)
            end = source.tell() - machine.avail_in
            if machine.data_type & 128 and not machine.data_type & 64:
                state["point"] = {"stored": end, "plain": produced, "bits": machine.data_type & 7,
                                  "dictionary": base64.b64encode(history).decode("ascii")}
            if result == 1:
                _require(end == stored_size - 4 and produced == logical_size and skip == 0)
                state["ended"] = True
                break
            _require(new or before != machine.avail_in or machine.data_type & 128)
    finally:
        lib.inflateEnd(ref)
    state["last_replayed_bytes"] = state["offset"] - start
    state["offset"] += len(output)
    state["adler"] = zlib.adler32(output, state["adler"])
    if state["ended"]:
        source.seek(stored_size - 4)
        _require(source.read(4) == state["adler"].to_bytes(4, "big") and not source.read(1))
    return bytes(output)


def advance(path, state, *, compressed_size, logical_size, byte_budget):
    """Return cursor, fresh logical bytes, fresh stored bytes, new bytes charged and completion."""
    _require(type(byte_budget) is int and byte_budget > 0 and compressed_size >= 8 and logical_size >= 0)
    with path.open("rb") as source:
        head = source.read(2)
        _require(len(head) == 2 and head[0] & 15 == 8 and head[0] >> 4 <= 7
                 and int.from_bytes(head, "big") % 31 == 0 and not head[1] & 32)
        if state:
            data = dict(state)
        else:
            data = {"offset": 0, "hashed": 0, "adler": 1, "ended": False, "last_replayed_bytes": 0,
                    "point": {"stored": 2, "plain": 0, "bits": 0, "dictionary": ""}}
        _require(0 <= data["hashed"] <= compressed_size and 0 <= data["offset"] <= logical_size)
        budget = min(byte_budget, 2 * 1024 * 1024)
        raw_allow = min(compressed_size - data["hashed"], budget if data["ended"] else budget // 2)
        raw_allow = max(raw_allow, int(budget == 1 and data["hashed"] < compressed_size))
        source.seek(data["hashed"])
        stored = source.read(raw_allow)
        _require(len(stored) == raw_allow)
        data["hashed"] += raw_allow
        room = budget - len(stored)
        result = _inflate(source, data, compressed_size, logical_size, room) if room and not data["ended"] else b""
        return data, result, stored, len(stored) + len(result), data["ended"] and data["hashed"] == compressed_size
