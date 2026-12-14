"""Small immutable publication references used only for the first financial delivery clock."""
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from china_stock_sim.ledger.backup_links import owned_regular

_LIMIT = 65536


def _path(root, generation):
    if not isinstance(generation, str) or not re.fullmatch('[0-9a-f]{64}', generation):
        raise ValueError('invalid delivery generation')
    return owned_regular(root, Path('reports/dashboard-snapshots/clock-publications') / (generation + '.json'))


def _bytes(path):
    with path.open('rb') as stream:
        raw = stream.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise ValueError('publication reference is too large')
    return raw


def remember_report(root, generation, raw):
    """Create once. An existing reference must match byte-for-byte, including under concurrent creation."""
    if len(raw) > _LIMIT or not isinstance(json.loads(raw), dict):
        raise ValueError('invalid publication reference')
    path = _path(root, generation)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if _bytes(path) != raw:
            raise ValueError('different publication is already registered')
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        tmp = Path(temp.name)
        try:
            temp.write(raw)
            temp.flush()
            os.fsync(temp.fileno())
            try:
                os.link(tmp, path)
            except FileExistsError:
                if _bytes(path) != raw:
                    raise ValueError('different publication won concurrent registration') from None
        finally:
            tmp.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def candidates(root, previous, day):
    if previous.get('session') != day:
        return {}, {}
    rows, reports = {}, {}
    for item in (previous.get('first_financial_delivery'), previous.get('historical_delivery'), previous):
        if not isinstance(item, dict):
            continue
        key = item.get('delivery_generation')
        if not isinstance(key, str) or key in rows or not item.get('delivered_at'):
            continue
        try:
            report = json.loads(_bytes(_path(root, key)))
            if isinstance(report, dict):
                rows[key], reports[key] = item, report
        except (OSError, ValueError, UnicodeError, RecursionError):
            continue
    return rows, reports


def compact(witness, proof):
    return {'delivery_generation': proof['generation'], 'delivery_versions': proof['delivery_versions'],
            'delivered_at': witness['observed_at'], 'native_observation': witness,
            'delivery_evidence': {k: proof.get(k) for k in (
                'generation', 'ready_after', 'complete', 'coverage_complete', 'pending_count', 'run_outcome',
                'run_receipt', 'verified_capture_id', 'verified_capture_receipt')}}


def original_endpoint(settings, row, closure, day, target, now, fourth):
    """Reread the named formal native observation and owning process END. Never accept a saved timestamp alone."""
    from china_stock_sim.application.workflow_delivery_evidence import necessary_run_end
    from china_stock_sim.scheduler.status import _completion_witness, _instant

    try:
        g = row['delivery_generation']
        evidence = row['delivery_evidence']
        versions = closure['delivery_versions']
        run = evidence['run_receipt']
        matched = (closure.get('clock_comparison') or {}).get('matched', [])
        if (closure.get('complete') is not True or closure.get('coverage_complete') is not True
                or (g != closure.get('generation') and g not in matched)
                or row['delivery_versions'] != versions or evidence['generation'] != g
                or evidence.get('complete') is not True or evidence.get('coverage_complete') is not True
                or evidence.get('pending_count') != 0 or evidence.get('run_outcome') != 'COMPLETE'
                or run.get('delivery_generation') != g or run.get('session') != day or run.get('target_session') != target
                or run.get('verified_capture_id') != closure['verified_capture_id']
                or evidence.get('verified_capture_receipt') != closure['verified_capture_receipt']
                or evidence.get('verified_capture_id') != closure['verified_capture_id']):
            return None
        floor = _instant(closure['ready_after'])
        if floor != _instant(evidence['ready_after']):
            return None
        witness = _completion_witness(settings, g, versions, day, target, now, floor, fourth)
        saved = row['native_observation']
        if not witness or any(witness[k] != saved.get(k) for k in (
                'sampled_at', 'observed_at', 'pid', 'process_instance', 'delivery_generation', 'delivery_versions')):
            return None
        at = _instant(witness['observed_at'])
        end = _instant(necessary_run_end(settings.root, run, evidence=evidence))
        if at != _instant(row['delivered_at']) or not floor <= end <= now:
            return None
        return max(at, end)
    except (ValueError, KeyError, TypeError, OSError, AttributeError):
        return None


def choose(settings, rows, closure, day, target, now, fourth, *, current_row=None, current_end=None):
    anchor, earliest = current_row, current_end
    for key, row in rows.items():
        if earliest and anchor and key == anchor.get('delivery_generation'):
            continue
        endpoint = original_endpoint(settings, row, closure, day, target, now, fourth)
        if endpoint and (not earliest or endpoint < earliest):
            anchor = compact(row['native_observation'], {**row['delivery_evidence'],
                             'delivery_versions': row['delivery_versions']})
            earliest = endpoint
    return anchor, earliest


def remember_current_report(settings, evidence):
    path = owned_regular(settings.root, settings.report.parent.relative_to(settings.root) / '.publication.json')
    raw = _bytes(path)
    if hashlib.sha256(raw).hexdigest() != evidence['publication_sha256']:
        raise ValueError('publication changed during dashboard publication')
    registered = _path(settings.root, evidence['generation'])
    if registered.is_file():
        if _bytes(registered) != raw:
            raise ValueError('registered publication differs')
        return
    from china_stock_sim.application.delivery_reports import preserve_inputs

    preserve_inputs(settings, json.loads(raw))
    remember_report(settings.root, evidence['generation'], raw)
