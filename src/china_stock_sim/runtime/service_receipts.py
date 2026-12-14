"""Bounded local indexes of actual invocation boundaries and homepage maintenance results."""
import fcntl
import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

from china_stock_sim.scheduler.process import probe_process

ROLES = ('workflow', 'homepage', 'upload')
BASE = 'data/state/runtime-observation'
TOKEN = re.compile(r'^[A-Za-z0-9_.:-]{1,128}$')


def _file(root, name):
    from .recording import owned
    return owned(root, BASE + '/' + name)


def _read(path):
    if not path.exists():
        return {}
    with path.open('rb') as stream:
        raw = stream.read(32769)
    if len(raw) > 32768:
        raise ValueError('SERVICE_RECEIPT_LIMIT')
    return json.loads(raw)


def _update(root, name, update):
    # A failed auxiliary index must never change the callback or its real execution receipt.
    try:
        path = _file(root, name + '.json')
        path.parent.mkdir(parents=True, exist_ok=True)
        with _file(root, name + '.lock').open('a') as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            value = update(_read(path))
            fd, tmp = tempfile.mkstemp(dir=path.parent)
            try:
                with os.fdopen(fd, 'w') as stream:
                    json.dump(value, stream, ensure_ascii=False, separators=(',', ':'))
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(tmp, path)
            finally:
                Path(tmp).unlink(missing_ok=True)
    except (ValueError, OSError, TypeError, KeyError, AttributeError):
        return


def boundary(root, event):
    role, identity = event['task'], event['invocation_id']
    if role not in ROLES or not re.fullmatch('[0-9a-f]{32}', identity):
        return
    def merge(previous):
        rows = {r['id']: r for r in previous.get('items', [])}
        row = rows.setdefault(identity, {'id': identity})
        if event['event'] == 'START':
            row.update(start=event['recorded_at'], pid=event.get('pid'), birth=event.get('process_birth'))
        else:
            outcome = event.get('result', {})
            row.update(end=event['recorded_at'], exit_code=event.get('exit_code'),
                       state=event.get('result_state'), outcome=outcome.get('run_outcome'),
                       reason=outcome.get('reason') or event.get('error_code'), run_id=outcome.get('run_id'))
        return {'items': sorted(rows.values(), key=lambda r:r.get('end') or r.get('start') or '', reverse=True)[:6]}
    _update(root, role, merge)


def maintenance(root, name, result, at):
    from .recording import retention_change_fields

    if name not in ('archive', 'retention'):
        return
    def merge(previous):
        def code(key):
            value = result.get(key)
            return value if isinstance(value, str) and TOKEN.fullmatch(value) else None
        fields = {k: result[k] for k in ('cursor_bytes', 'nodes_checked', 'bytes_scanned', 'blocked_sources',
                  'pending_sources', 'source_count', 'sources_reused', 'parser_version', 'node_budget', 'required_bytes', 'configured_bytes') if type(result.get(k)) is int}
        if name == 'retention':
            fields.update(retention_change_fields(result))
        if isinstance(result.get('source_id'), str) and re.fullmatch('[0-9a-f]{64}', result['source_id']):
            fields['source_id'] = result['source_id']
        if type(result.get('reference_inventory_complete')) is bool:
            fields['reference_inventory_complete'] = result['reference_inventory_complete']
        fields.update(at=at, state=code('state'), reason=code('reason'), changed=result.get('changed') is True)
        last = previous.get('last', {})
        if fields.get('source_id') and all(fields.get(key) == last.get(key) for key in ('source_id','state','reason','cursor_bytes','nodes_checked')):
            fields['first_seen_at'] = last.get('first_seen_at') or last.get('at')
            fields['repeats'] = min(1_000_000, int(last.get('repeats', 1)) + 1)
        if fields['state'] in ('COMPLETE', 'READY', 'UNCHANGED', 'ARCHIVED'):
            previous['last_success_at'] = at
        if fields['changed'] or fields.get('bytes_scanned', 0) and fields.get('cursor_bytes', 0) > 0:
            previous['last_progress_at'] = at
        return {**previous, 'last': fields}
    _update(root, name, merge)


def recent(root, sampled):
    from .recording import retention_change_fields

    now = sampled if isinstance(sampled, datetime) else datetime.fromisoformat(sampled)
    def eligible(stamp):
        try:
            return datetime.fromisoformat(stamp) <= now
        except (TypeError, ValueError):
            return False
    output = {}
    for role in ROLES:
        try:
            rows = _read(_file(root, role + '.json')).get('items', [])
            previous, current = [], []
            for row in rows:
                if not isinstance(row, dict) or not re.fullmatch('[0-9a-f]{32}', str(row.get('id'))):
                    continue
                row = {k: row[k] for k in ('id', 'pid', 'birth', 'exit_code', 'start', 'end', 'state', 'outcome', 'reason', 'run_id')
                       if k in row and (k in ('pid', 'exit_code') and type(row[k]) is int or
                           k in ('start','end') and eligible(row[k]) or
                           k == 'birth' and isinstance(row[k], str) and re.fullmatch(r'[A-Za-z0-9 :+\-]{1,80}', row[k]) or
                           k in ('id','state','outcome','reason','run_id') and isinstance(row[k], str) and TOKEN.fullmatch(row[k]))}
                if eligible(row.get('end')):
                    previous.append(row)
                elif eligible(row.get('start')):
                    process = probe_process(row['pid']) if row.get('birth') and type(row.get('pid')) is int else {}
                    live = process.get('state') == 'ALIVE' and process.get('birth') == row.get('birth')
                    (current if live else previous).append({**row, 'end': None, 'state': 'RUNNING' if live else 'END_UNCONFIRMED'})
            output[role] = {'current': max(current, key=lambda r:r['start'], default=None),
                'previous': max(previous, key=lambda r:r.get('end') or r['start'], default=None)}
        except (ValueError, TypeError, OSError, KeyError, AttributeError):
            output[role] = {}
    for name in ('archive', 'retention'):
        try:
            value = _read(_file(root, name + '.json'))
            last = value.get('last', {})
            safe = {k: last[k] for k in ('at','state','reason','changed','source_id','first_seen_at','repeats',
                     'reference_inventory_complete','cursor_bytes','nodes_checked','bytes_scanned','blocked_sources',
                     'pending_sources','source_count','sources_reused','parser_version','node_budget','required_bytes','configured_bytes')
                    if k in last and (type(last[k]) in (bool,int) or k in ('at','first_seen_at') and eligible(last[k]) or
                                      k in ('state','reason','source_id') and isinstance(last[k], str) and TOKEN.fullmatch(last[k]))}
            if name == 'retention':
                safe.update(retention_change_fields(last))
            output[name] = ({'last':safe, **{k:value[k] for k in ('last_success_at','last_progress_at') if eligible(value.get(k))}}
                            if eligible(safe.get('at')) else {})
        except (ValueError, TypeError, OSError, AttributeError):
            output[name] = {}
    return output
