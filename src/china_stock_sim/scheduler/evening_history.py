"""Bound the published evening summaries identically for readers and writers."""

import json
from datetime import date

from china_stock_sim.market.storage import atomic_text

MAX_TARGETS = 366
MAX_BYTES = 2 * 1024 * 1024


def read_outcomes(path):
    try:
        with path.open('rb') as stream:
            raw = stream.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return {}
    if len(raw) > MAX_BYTES:
        raise ValueError('晚间汇总超过大小上限')
    rows = json.loads(raw)
    if not isinstance(rows, dict) or len(rows) > MAX_TARGETS or any(
            date.fromisoformat(day).isoformat() != day or not isinstance(row, dict)
            for day, row in rows.items()):
        raise ValueError('晚间汇总格式无效')
    return rows


def save_outcome(path, target, row):
    rows = read_outcomes(path)
    if date.fromisoformat(target).isoformat() != target:
        raise ValueError('晚间目标日期无效')
    previous = rows.get(target, {})
    if previous.get('session') == row.get('session'):
        first = previous.get('historical_delivery')
        if not first and previous.get('delivery_generation') and previous.get('native_observation'):
            first = {k: previous.get(k) for k in ('delivered_at', 'delivery_generation', 'delivery_versions',
                                                   'native_observation', 'delivery_evidence')}
        if previous.get('first_financial_delivery') and not row.get('first_financial_delivery'):
            row = {**row, 'first_financial_delivery': previous['first_financial_delivery']}
        if first:
            row = {**row, 'historical_delivery': first}
    if rows.get(target) == row:
        return
    rows[target] = row
    payload = json.dumps(dict(sorted(rows.items())[-MAX_TARGETS:]), separators=(',', ':'))
    if len(payload.encode()) > MAX_BYTES:
        raise ValueError('晚间汇总超过大小上限')
    atomic_text(path, payload)
