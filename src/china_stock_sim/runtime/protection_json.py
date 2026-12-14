"""Resumable lexical JSON validation for large, plain protection sources."""
import hashlib
import json
import re

WINDOW = 2 * 1024 * 1024
MAX_TOKEN = 8 * 1024 * 1024
MAX_NODES = 10_000_000
MAX_DEPTH = 512
VERSION = 1
SPACE = re.compile(rb'[ \t\r\n]*')
TOKEN = re.compile(rb'"[^"\\\x00-\x1f]*+(?:\\.[^"\\\x00-\x1f]*+)*+"|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[Ee][+-]?[0-9]+)?|true|false|null|[\[\]{},:]')
SCALARS = b'"-0123456789tfn'


def _accept(stack, token):
    """Top-of-stack states distinguish an empty container from a trailing comma."""
    kind, top = token[0], stack[-1]
    if top in ('key_or_end', 'key') and kind == 34:
        stack[-1] = 'colon'
        return True
    if top == 'colon' and token == b':':
        stack[-1] = 'object_value'
        return False
    if top in ('object_end', 'key_or_end') and token == b'}':
        stack.pop()
        return False
    if top in ('array_end', 'value_or_end') and token == b']':
        stack.pop()
        return False
    if top in ('object_end', 'array_end') and token == b',':
        stack[-1] = 'key' if top == 'object_end' else 'array_value'
        return False
    if top not in ('root', 'object_value', 'array_value', 'value_or_end') or kind not in SCALARS + b'{[':
        raise ValueError('PROTECTION_JSON_INVALID')
    stack[-1] = 'done' if top == 'root' else 'object_end' if top == 'object_value' else 'array_end'
    if token in (b'{', b'['):
        if len(stack) >= MAX_DEPTH:
            raise ValueError('PROTECTION_JSON_DEPTH_LIMIT')
        stack.append('key_or_end' if token == b'{' else 'value_or_end')
    return True


def advance(path, size, cursor, byte_budget, node_budget, pattern):
    offset = cursor.get('offset', 0)
    stack = list(cursor.get('stack', ['root']))
    nodes = cursor.get('nodes', 0)
    references = set(cursor.get('references', ()))
    span = min(byte_budget, cursor.get('token_window', WINDOW))
    with path.open('rb') as stream:
        stream.seek(offset)
        content = stream.read(min(size - offset, span))
    eof = offset + len(content) == size
    pos, consumed_nodes = 0, 0
    while pos < len(content) and consumed_nodes < node_budget:
        pos = SPACE.match(content, pos).end()
        if pos == len(content):
            break
        token = TOKEN.match(content, pos)
        # A token at the edge may have more digits, an escape, or a closing quote in the next read.
        if token is None or (not eof and token.end() == len(content) and content[pos] in SCALARS):
            if eof:
                raise ValueError('PROTECTION_JSON_INVALID')
            break
        raw = token[0]
        if raw[0] != 34 and raw[0] in SCALARS and token.end() < len(content) and content[token.end()] not in b' \t\r\n,]}':
            # An incomplete exponent can straddle a slice.
            if not eof and len(content) - token.end() < 3:
                break
            raise ValueError('PROTECTION_JSON_INVALID')
        if raw[0] == 34:
            decoded = json.loads(raw).encode('utf-8', 'surrogatepass')
            references.update(m[0].decode('ascii') for m in pattern.finditer(decoded))
        if _accept(stack, raw):
            consumed_nodes += 1
        pos = token.end()
    nodes += consumed_nodes
    if nodes > MAX_NODES:
        raise ValueError('PROTECTION_JSON_NODE_LIMIT')
    if not eof and pos == 0 and span >= MAX_TOKEN:
        raise ValueError('PROTECTION_JSON_TOKEN_LIMIT')
    previous = bytes.fromhex(cursor.get('segment_digest', '00' * 32))
    chain = (hashlib.sha256(previous + offset.to_bytes(8, 'big') + hashlib.sha256(content[:pos]).digest()).hexdigest()
             if pos else previous.hex())
    offset += pos
    if offset == size:
        if stack != ['done']:
            raise ValueError('PROTECTION_JSON_INVALID')
        return {'done': True, 'bytes': size, 'segment_chain_sha256': chain, 'json_nodes': nodes,
                'references': sorted(references), 'source_type': 'SEGMENTED_JSON'}, len(content)
    window = min(MAX_TOKEN, 2 * span) if pos == 0 else WINDOW
    return {'offset': offset, 'stack': stack, 'nodes': nodes, 'references': sorted(references),
            'segment_digest': chain, 'token_window': window,
            'min_token_bytes': min(window, size - offset) if pos == 0 else 0}, len(content)
