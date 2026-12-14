"""Checkpoint SHA-256 using its eight chaining words and at most one pending block.

State files stay under the owner-only protection cache. No reference text or
digest state is returned to operational logging. Each final hash is the normal
SHA-256 of the original byte stream, independent of the slice boundaries.
"""
import ctypes
import ctypes.util
import re
import struct
import sys
from functools import lru_cache

IV = bytes.fromhex('6a09e667bb67ae853c6ef372a54ff53a510e527f9b05688c1f83d9ab5be0cd19')
MASK = (1 << 32) - 1
CONSTANTS = struct.unpack('>64I', bytes.fromhex(
    '428a2f9871374491b5c0fbcfe9b5dba53956c25b59f111f1923f82a4ab1c5ed5'
    'd807aa9812835b01243185be550c7dc372be5d7480deb1fe9bdc06a7c19bf174'
    'e49b69c1efbe47860fc19dc6240ca1cc2de92c6f4a7484aa5cb0a9dc76f988da'
    '983e5152a831c66db00327c8bf597fc7c6e00bf3d5a7914706ca635114292967'
    '27b70a852e1b21384d2c6dfc53380d13650a7354766a0abb81c2c92e92722c85'
    'a2bfe8a1a81a664bc24b8b70c76c51a3d192e819d6990624f40e3585106aa070'
    '19a4c1161e376c082748774c34b0bcb5391c0cb34ed8aa4a5b9cca4f682e6ff3'
    '748f82ee78a5636f84c878148cc7020890befffa a4506ceb bef9a3f7 c67178f2'))


def _rotate(value, bits):
    return ((value >> bits) | (value << (32 - bits))) & MASK


def _blocks_python(words, data):
    """FIPS 180-4 fallback on systems without the verified native block transform."""
    for offset in range(0, len(data), 64):
        schedule = list(struct.unpack_from('>16I', data, offset))
        for i in range(16, 64):
            x, y = schedule[i-15], schedule[i-2]
            s0 = _rotate(x, 7) ^ _rotate(x, 18) ^ (x >> 3)
            s1 = _rotate(y, 17) ^ _rotate(y, 19) ^ (y >> 10)
            schedule.append((schedule[i-16] + s0 + schedule[i-7] + s1) & MASK)
        a,b,c,d,e,f,g,h = words
        for k,w in zip(CONSTANTS, schedule):
            t1 = h + (_rotate(e, 6) ^ _rotate(e, 11) ^ _rotate(e, 25)) + ((e & f) ^ (~e & g)) + k + w
            t2 = (_rotate(a, 2) ^ _rotate(a, 13) ^ _rotate(a, 22)) + ((a & b) ^ (a & c) ^ (b & c))
            a,b,c,d,e,f,g,h = (t1 + t2) & MASK,a,b,c,(d + t1) & MASK,e,f,g
        words = tuple((v + w) & MASK for v,w in zip(words, (a,b,c,d,e,f,g,h)))
    return words


@lru_cache(maxsize=1)
def _native_blocks():
    # Only work on complete blocks. Export the standardized words, never persist
    # native pointers or an SDK-specific context. Validate both initialization
    # and non-initial state against portable SHA before enabling acceleration.
    try:
        mac = sys.platform == 'darwin'
        library = '/usr/lib/libSystem.B.dylib' if mac else ctypes.util.find_library('crypto')
        if not library:
            return None
        lib = ctypes.CDLL(library)
        prefix = 'CC_SHA256' if mac else 'SHA256'
        init, update = getattr(lib, prefix + '_Init'), getattr(lib, prefix + '_Update')
        init.argtypes = [ctypes.c_void_p]
        update.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32 if mac else ctypes.c_size_t]
        words = struct.unpack('>8I', IV)
        ctx = ctypes.create_string_buffer(512)
        if init(ctx) != 1:
            return None
        offset = ctx.raw.find(struct.pack('=8I', *words))
        if offset not in (0, 8):
            return None

        def blocks(state, data):
            if not data:
                return state
            area = ctypes.create_string_buffer(512)
            if init(area) != 1:
                raise ValueError('PROTECTION_HASH_UNAVAILABLE')
            struct.pack_into('=8I', area, offset, *state)
            if update(area, data, len(data)) != 1:
                raise ValueError('PROTECTION_HASH_UNAVAILABLE')
            return struct.unpack_from('=8I', area, offset)

        sample = bytes(range(64))
        prior = _blocks_python(words, sample)
        if blocks(words, sample) == prior and blocks(prior, sample * 3) == _blocks_python(prior, sample * 3):
            return blocks
    except (AttributeError, OSError, ValueError):
        pass
    return None


class Digest:
    def __init__(self, saved=None):
        saved = saved or {}
        self.words = struct.unpack('>8I', bytes.fromhex(saved.get('words', IV.hex())))
        self.tail = bytes.fromhex(saved.get('tail', ''))
        self.count = saved.get('count', 0)
        if (type(self.count) is not int or not 0 <= self.count < 1 << 61
                or len(self.tail) >= 64 or len(self.tail) != self.count % 64):
            raise ValueError('PROTECTION_HASH_CURSOR_INVALID')

    def update(self, data):
        if not data:
            return
        self.count += len(data)
        data = self.tail + data
        full = len(data) - len(data) % 64
        self.tail = data[full:]
        if full:
            self.words = (_native_blocks() or _blocks_python)(self.words, data[:full])

    def export(self):
        return {'words': struct.pack('>8I', *self.words).hex(), 'tail': self.tail.hex(), 'count': self.count}

    def hexdigest(self):
        pad = b'\x80' + b'\0' * ((55 - self.count) % 64) + struct.pack('>Q', self.count * 8)
        words = (_native_blocks() or _blocks_python)(self.words, self.tail + pad)
        return struct.pack('>8I', *words).hex()


CHUNK = 1024 * 1024


def reference_scan(data, previous, references, pattern):
    # Preserve raw slash escapes across input chunks. Store only a possible
    # partial path starting with a recognized prefix, never unrelated prose.
    combined = previous + data
    text = combined.replace(b'\\/', b'/').replace(b'\\u002f', b'/').replace(b'\\u002F', b'/')
    references.update(match[0].decode('ascii') for match in pattern.finditer(text))
    tail = combined[-256:]
    begin = max(tail.rfind(b'logs'), tail.rfind(b'data'))
    if begin >= 0 and re.fullmatch(rb'[a-zA-Z0-9./_\\-]{1,255}', tail[begin:]):
        return tail[begin:]
    for n in (3, 2, 1):
        if len(tail) >= n and any(prefix.startswith(tail[-n:]) for prefix in (b'logs', b'data')):
            return tail[-n:]
    return b''


def plain(path, size, state, allowance, pattern=None):
    checksum = Digest(state.get('hash'))
    offset = state.get('offset', 0)
    if offset != checksum.count or not 0 <= offset <= size:
        raise ValueError('PROTECTION_OFFSET_INVALID')
    references = set(state.get('references', ()))
    carry = bytes.fromhex(state.get('carry', ''))
    consumed = 0
    with path.open('rb') as stream:
        stream.seek(offset)
        while offset + consumed < size and consumed < allowance:
            chunk = stream.read(min(CHUNK, size - offset - consumed, allowance - consumed))
            if not chunk:
                raise ValueError('PROTECTION_SOURCE_CHANGED')
            checksum.update(chunk)
            if pattern:
                carry = reference_scan(chunk, carry, references, pattern)
            consumed += len(chunk)
    if offset + consumed == size:
        return {'done': True, 'bytes': size, 'sha256': checksum.hexdigest(),
                'references': sorted(references), 'source_type': 'TEXT_OR_ARCHIVED_BYTES',
                'json_nodes': 0}, consumed
    return {'offset': offset + consumed, 'hash': checksum.export(), 'carry': carry.hex(),
            'references': sorted(references)}, consumed
