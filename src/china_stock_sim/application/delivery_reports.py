"""Verify the financial contents of two report publications for first-delivery timing."""
import csv
import hashlib
import io
import json
import os
import re
import tempfile
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path

from china_stock_sim.common.audit_archive import DIRECTORY, MAGIC, layout, read_evidence
from china_stock_sim.common.evidence_objects import put_blob
from china_stock_sim.ledger.backup_links import identity, owned_regular

# Historical comparison is optional. Unknown, unsupported or oversized originals
# leave the current independently verified delivery endpoint in effect.
_MAX = 64 * 1024 * 1024
_TRADES = re.compile(r'^(.+-all-trades)-([a-f0-9]{16})\.csv$')
_SCRIPTS = re.compile(r'<script type="application/json" id="([^"]+)">(.*?)</script>', re.S)


def _special(settings, publication):
    fixed, dynamic = {}, {}
    main = str(settings.report.relative_to(settings.root))
    for name, digest in publication['files'].items():
        if not isinstance(digest, str) or not re.fullmatch('[a-f0-9]{64}', digest):
            raise ValueError('invalid report asset digest')
        match = _TRADES.fullmatch(name)
        if name == main:
            label = 'index'
        elif not match:
            fixed[name] = digest
            continue
        elif not digest.startswith(match[2]):
            raise ValueError('trade export name differs from its content digest')
        else:
            label = match[1]
        if label in dynamic:
            raise ValueError('duplicate report asset')
        dynamic[label] = name, digest
    if 'index' not in dynamic:
        raise ValueError('report index missing')
    return fixed, dynamic


def _raw(path, digest):
    with path.open('rb') as stream:
        raw = stream.read(_MAX + 1)
    if len(raw) > _MAX or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError('report original changed or exceeds historical comparison size')
    return raw


def _stored(settings, digest):
    return owned_regular(settings.root, Path(DIRECTORY) / (digest + '.evidence'))


def _prior(settings, name, digest):
    if _stored(settings, digest).exists():
        return read_evidence(settings.root, digest, digest, max_bytes=_MAX)
    return _raw(owned_regular(settings.root, name), digest)


def preserve_inputs(settings, publication):
    _, dynamic = _special(settings, publication)
    for name, digest in dynamic.values():
        stored = _stored(settings, digest)
        if stored.exists():
            read_evidence(settings.root, digest, digest, max_bytes=_MAX)
            continue
        raw = _prior(settings, name, digest)
        ref = put_blob(settings.root, raw, max_bytes=_MAX, encoding='bytes+zlib')
        if ref['_evidence_ref']['sha256'] != digest:
            raise ValueError('financial report archive digest mismatch')
        wrapper = MAGIC + json.dumps(dict(format=1, sha256=digest, bytes=len(raw), object_ref=ref),
                                     sort_keys=True, separators=(',', ':')).encode() + b'\n'
        stored.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=stored.parent, delete=False) as temp:
            path = Path(temp.name)
            try:
                temp.write(wrapper)
                temp.flush()
                os.fsync(temp.fileno())
                try:
                    os.link(path, stored)
                except FileExistsError:
                    read_evidence(settings.root, digest, digest, max_bytes=_MAX)
            finally:
                path.unlink(missing_ok=True)
    fd = os.open(stored.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _stamp(path):
    try:
        return identity(path)
    except (OSError, ValueError):
        return None


def reference_guards(settings, publications, current):
    guards = {}
    for key, publication in publications.items():
        try:
            _, old = _special(settings, publication)
            _, new = _special(settings, current)
            for label, (original_name, digest) in old.items():
                if new.get(label, (None, None))[1] == digest:
                    continue
                stored = _stored(settings, digest)
                stamp = _stamp(stored)
                if stamp is None:
                    guards[digest] = [None, _stamp(owned_regular(settings.root, original_name))]
                    continue
                guard = [stamp]
                try:
                    entry = layout(settings.root, digest, digest)
                    if entry['storage'] == 'COMPRESSED':
                        relative = entry['object_ref']['_evidence_ref']['path']
                        guard.append(_stamp(owned_regular(settings.root, relative)))
                except (ValueError, KeyError, TypeError, OSError):
                    guard.append('UNREADABLE')
                guards[digest] = guard
        except (ValueError, KeyError, TypeError, OSError, AttributeError):
            guards[key] = 'UNREADABLE'
    return guards


def _date(value):
    if not isinstance(value, str) or datetime.fromisoformat(value).utcoffset() is None:
        raise ValueError('invalid report observation time')


def _remove_date(row, key):
    if key in row:
        _date(row.pop(key))


def _embedded(raw):
    parts = _SCRIPTS.findall(raw.decode('utf-8'))
    data = {key: json.loads(value) for key, value in parts}
    if set(data).difference({'report-data'}) != {k for k in data if k.startswith('history-')} or len(data) != len(parts):
        raise ValueError('unexpected or duplicate report dataset')
    rows = data['report-data']
    if not isinstance(rows, list) or len(rows) != 4 or len(parts) != len(rows) + 1:
        raise ValueError('incomplete account datasets')
    for row in rows:
        _remove_date(row, 'snapshot_at')
        _remove_date(row['account'], 'snapshot_at')
        _remove_date(row['trading'], 'knowledge_cutoff')
    for key, value in data.items():
        if key.startswith('history-'):
            _remove_date(value, 'snapshot_at')
    return data


_STAMP = r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}'
_VOID = frozenset('area base br col embed hr img input link meta param source track wbr'.split())


class _VisibleFinancialText(HTMLParser):
    def __init__(self, exports):
        super().__init__(convert_charrefs=True)
        self.exports = exports
        self.bindings = []
        self.stack = []
        self.rows = []
        self.runtime_row = None

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        for key, value in attrs:
            if key in ('href', 'src', 'value', 'selected', 'title', 'datetime') or key.startswith('data-'):
                if tag == 'a' and key == 'href' and value in self.exports:
                    value = self.exports[value]
                elif tag == 'time' and key == 'datetime' and values.get('id') == 'updated':
                    _date(value)
                    value = 'generation_time'
                self.bindings.append((tag, key, value))
        if tag not in _VOID:
            self.stack.append((tag, values))
            if len(self.stack) > 100:
                raise ValueError('invalid report nesting')
        if tag == 'tr' and any(a.get('data-public-section') == 'runtime' for _, a in self.stack):
            self.runtime_row = []

    def handle_endtag(self, tag):
        if tag == 'tr' and self.runtime_row is not None:
            row = self.runtime_row
            if not (len(row) == 4 and re.fullmatch(r'\d{4}-\d{2}-\d{2}', row[0])
                    and row[1:] == ['该状态尚无中文解释，本户该日字段待核', '已成功', '—']):
                self.rows.extend(row)
            self.runtime_row = None
        for offset in range(len(self.stack) - 1, -1, -1):
            if self.stack[offset][0] == tag:
                del self.stack[offset:]
                break

    def handle_data(self, text):
        text = text.strip()
        if not text or not self.stack or self.stack[-1][0] in ('script', 'style'):
            return
        tag, attrs = self.stack[-1]
        if tag == 'time' and attrs.get('id') == 'updated' and re.fullmatch(_STAMP, text):
            text = '生成时间'
        elif tag == 'p':
            if attrs.get('class') == 'notice':
                if text.startswith('业务净用时 ') and ' · 目标 ' in text:
                    text = '业务净用时 · 目标 ' + text.split(' · 目标 ', 1)[1]
                text = re.sub(r'(采样 )' + _STAMP + '$', r'\1时间', text)
            elif text.startswith('全部已记录成交，截至快照 '):
                text = re.sub('^全部已记录成交，截至快照 ' + _STAMP + '。', '全部已记录成交，截至快照。', text)
            elif text.startswith('账务完成至 ') and attrs.get('class') == 'muted':
                text = re.sub(r'(快照时间（北京时间）)' + _STAMP + '$', r'\1时间', text)
        if self.runtime_row is not None:
            self.runtime_row.append(text)
        else:
            self.rows.append(text)


def _visible(raw, exports):
    parser = _VisibleFinancialText(exports)
    parser.feed(raw.decode('utf-8'))
    parser.close()
    return parser.rows, parser.bindings


def _same_index(before, after, old_exports, current_exports):
    old, new = _embedded(before), _embedded(after)
    for left, right in zip(old['report-data'], new['report-data'], strict=True):
        a, b = left['account'], right['account']
        if a.get('last_rendered_revision') != b.get('last_rendered_revision'):
            previous, latest = a.get('last_rendered_revision'), b.get('last_rendered_revision')
            if not (type(previous) is int and type(latest) is int and 0 <= previous < latest == right['report_revision']):
                return False
            a['last_rendered_revision'] = latest
    return old == new and _visible(before, old_exports) == _visible(after, current_exports)


def _trade_rows(raw):
    rows = csv.reader(io.StringIO(raw.decode('utf-8-sig'), newline=''), strict=True)
    header = next(rows)
    if len(header) != len(set(header)):
        raise ValueError('trade export duplicates columns')
    index = header.index('snapshot_at')
    yield header
    for row in rows:
        if len(row) != len(header):
            raise ValueError('trade export row width differs')
        _date(row.pop(index))
        yield row


def equivalent(settings, original, current):
    """Only the main rendering and named observation dates may change."""
    try:
        if {k: v for k, v in original.items() if k != 'files'} != {k: v for k, v in current.items() if k != 'files'}:
            return False
        fixed, old = _special(settings, original)
        updated, new = _special(settings, current)
        if fixed != updated or set(old) != set(new):
            return False
        for label, (old_name, digest) in old.items():
            name, current_digest = new[label]
            if digest == current_digest:
                continue
            before = _prior(settings, old_name, digest)
            after = _raw(owned_regular(settings.root, name), current_digest)
            if label == 'index':
                old_exports = {Path(v[0]).name: k for k, v in old.items() if k != 'index'}
                new_exports = {Path(v[0]).name: k for k, v in new.items() if k != 'index'}
                if not _same_index(before, after, old_exports, new_exports):
                    return False
            elif not all(a == b for a, b in zip(_trade_rows(before), _trade_rows(after), strict=True)):
                return False
        return True
    except (OSError, ValueError, UnicodeError, KeyError, TypeError, AttributeError, IndexError, StopIteration, RuntimeError, csv.Error):
        return False
