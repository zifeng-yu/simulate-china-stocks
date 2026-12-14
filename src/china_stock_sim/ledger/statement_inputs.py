"""Detect changed public facts behind published statements without rewriting trades."""

import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from decimal import Decimal, InvalidOperation
from threading import get_ident
from time import monotonic

from china_stock_sim.common.event_accounting_scope import event_accounting_scope
from china_stock_sim.config import local_path
from china_stock_sim.ledger.decision_evidence import (
    _metric,
    _receipt,
    _save_receipt,
    verification_identity,
)
from china_stock_sim.ledger.evidence import document
from china_stock_sim.ledger.kernel import LedgerError, canonical, digest
from china_stock_sim.market.contracts import aware_time, session_date
from china_stock_sim.market.storage import write_json
from china_stock_sim.runtime.recording import emit_event

QUERY_FIELDS = {
    'calendar': {'start', 'end', 'knowledge_cutoff'},
    'calendar_operation': {'operation', 'day', 'knowledge_cutoff'},
    'prices': {'code', 'start', 'end', 'knowledge_cutoff'},
    'events': {'code', 'knowledge_cutoff'},
    'event_coverage': {'code', 'start', 'end', 'knowledge_cutoff'},
}
EVENT_FIELDS = {
    'event_id', 'code', 'kind', 'status', 'proposal_date', 'proposal_date_candidates', 'record_date', 'ex_date',
    'payment_date', 'share_listing_date', 'cash_per_share', 'bonus_per_share',
    'capital_per_share', 'conflicts', 'unknown_fields', 'terms_ready', 'tax_facts',
}
NUMBERS = {'close', 'cash_per_share', 'bonus_per_share', 'capital_per_share'}
AUDIT_FIELDS = {'_provenance', 'observation_ids', 'fetched_at', 'available_at',
                'raw_reference', 'source_evidence', 'sources'}
_REVIEW_SCOPE = ContextVar('statement_input_review_scope', default=None)
_REVIEW_MAX_ENTRIES = 4096
_REVIEW_MAX_BYTES = 16 * 1024 * 1024
_INDEX_LIMIT = 4 * 1024 * 1024


def _review_index(root, account):
    return local_path(root, 'data/state/verification/statement-review/' + digest(account) + '.json')


def _load_index(path, binding):
    try:
        if path.stat().st_size <= _INDEX_LIMIT:
            value = json.loads(path.read_bytes())
            body = value['body']
            if (value['sha256'] == digest(body) and body['binding'] == binding
                    and isinstance(body['days'], list) and isinstance(body['token'], dict)
                    and type(body['roll']) is int and body['roll'] >= 0
                    and type(body['ledger_position']) is int and body['ledger_position'] >= 0
                    and isinstance(body['through'], str)
                    and isinstance(body['codes'], dict) and isinstance(body['prices'], dict)
                    and isinstance(body['calendar'], dict)):
                return body
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def _changed_sessions(index, changes):
    sessions = set()
    for kind, code, day in changes:
        if kind == 'calendar':
            if not day:
                return None
            sessions.update(session for session, first in index['calendar'].items()
                            if (not first or first <= day) and day <= session)
        elif kind == 'bar':
            sessions.update(session for session, start, end in index['prices'].get(code, ())
                            if not day or (not start or start <= day) and (not end or day <= end))
        elif kind in {'event', 'event_batch', 'coverage'}:
            sessions.update(index['codes'].get(code, ()))
        else:
            continue
        if len(sessions) > 300:
            return None
    return sessions


def _review_get(scope, key):
    if scope is None or scope['disabled']:
        return None
    try:
        value = scope['values'].get(key)
        if value is not None:
            scope['metrics']['hits'] += 1
        return value
    except Exception:
        # Derived acceleration is disposable; its failure cannot become a
        # financial error or a successful validation result.
        scope['disabled'] = True
        scope['metrics']['disabled'] = True
        scope['values'] = {}
        return None


def _review_put(scope, key, value, size):
    if scope is None or scope['disabled']:
        return
    try:
        if (key not in scope['values'] and len(scope['values']) < _REVIEW_MAX_ENTRIES
                and scope['bytes'] + size <= _REVIEW_MAX_BYTES):
            scope['values'][key] = value
            scope['bytes'] += size
            scope['metrics'].update(entries=len(scope['values']), bytes=scope['bytes'])
    except Exception:
        scope['disabled'] = True
        scope['metrics']['disabled'] = True
        scope['values'] = {}


def _encoded_hash(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _statement_queries(statement, session, scope, owner, validator, proposal_scope=None):
    raw = statement.get('data_evidence')
    key = None
    if isinstance(raw, str):
        if scope is not None:
            key = ('statement', owner, statement['id'], session, statement['statement_revision'],
                   statement['knowledge_cutoff'], _encoded_hash(raw), validator, proposal_scope)
        compiled = _review_get(scope, key)
        if compiled is not None:
            return compiled
        try:
            queries = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise LedgerError('INTEGRITY_ERROR', '已发布账单输入证据损坏', session=session) from exc
    else:
        queries = raw
    if not isinstance(queries, list) or not queries:
        raise LedgerError('INTEGRITY_ERROR', '已发布账单缺少公开输入证据', session=session)
    compiled = []
    for item in queries:
        if not isinstance(item, dict):
            raise LedgerError('INTEGRITY_ERROR', '账单输入查询格式无效', session=session)
        method, kwargs = item.get('method'), item.get('kwargs')
        if (method not in QUERY_FIELDS or not isinstance(kwargs, dict)
                or not set(kwargs) <= QUERY_FIELDS[method] or 'knowledge_cutoff' not in kwargs):
            raise LedgerError('INTEGRITY_ERROR', '账单含不支持的输入查询', session=session)
        if aware_time(kwargs['knowledge_cutoff']) != aware_time(statement['knowledge_cutoff']):
            raise LedgerError('INTEGRITY_ERROR', '账单查询与知识截止不一致', session=session)
        before = canonical(_projection(method, item.get('result'), session, proposal_scope))
        compiled.append((method, canonical(kwargs), before))
    compiled = tuple(compiled)
    if key is not None:
        size = sum(len(part.encode('utf-8')) for item in compiled for part in item) + len(str(key))
        _review_put(scope, key, compiled, size)
    return compiled


def _semantic(value, field=None):
    if isinstance(value, dict):
        return {key: _semantic(item, key) for key, item in value.items() if key not in AUDIT_FIELDS}
    if isinstance(value, (list, tuple)):
        return [_semantic(item) for item in value]
    if value is not None and field in NUMBERS:
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            raise LedgerError('INTEGRITY_ERROR', '账单输入含无效数值') from None
        if not number.is_finite():
            raise LedgerError('INTEGRITY_ERROR', '账单输入含非有限数值')
        return format(number.normalize(), 'f')
    return value


def proposal_comparison_scope(tx):
    codes = frozenset(row['code'] for table in ('corporate_action_cases', 'entitlements', 'tax_items')
                      for row in tx.select(table, fields=('code',)))
    first_acquired = {}
    for lot in tx.select('position_lots', fields=('code', 'acquired_date')):
        date = lot['acquired_date']
        if isinstance(date, str):
            first_acquired[lot['code']] = min(first_acquired.get(lot['code'], date), date)
        else:
            first_acquired[lot['code']] = ''
    return tx.state.get('simulation_start_session'), codes, tuple(sorted(first_acquired.items()))


def _projection(method, result, day, proposal_scope=None):
    if not isinstance(result, dict) or not {'state', 'data', 'issues'} <= result.keys():
        raise LedgerError('INTEGRITY_ERROR', '账单缺少完整查询结果')
    state, data, issues = result['state'], result['data'], result['issues']
    if (state not in {'READY', 'PARTIAL', 'MISSING', 'WAITING_DATA', 'CONFLICT', 'CORRUPT'}
            or not isinstance(issues, (list, tuple))
            or any(not isinstance(row, dict) for row in issues)):
        raise LedgerError('INTEGRITY_ERROR', '账单输入状态或问题格式无效')
    if method == 'event_coverage':
        # A new daily coverage check may cover a wider interval with the same facts.
        return {'state': state, 'issues': _semantic(issues)}
    if method == 'events' and isinstance(data, list):
        relevant = [row for row in data if not row.get('record_date') or row['record_date'] <= day]
        data = [{key: value for key, value in row.items() if key in EVENT_FIELDS} for row in relevant]
        if proposal_scope:
            start, case_codes, acquired = proposal_scope
            first_acquired = dict(acquired)
            for row in data:
                record_date = row.get('record_date')
                code = row.get('code')
                # Before acquisition, proposal identity cannot determine
                # eligibility unless an existing case is being resolved.
                # Keep all economic/coverage inputs for valuation.
                if (start and record_date and code and code not in case_codes
                        and (record_date < start or code not in first_acquired
                             or record_date < first_acquired[code])):
                    row.pop('proposal_date', None)
                    row.pop('proposal_date_candidates', None)
        identities = {row.get('event_id') for row in relevant}
        issues = [row for row in issues if not row.get('event_id') or row['event_id'] in identities]
        if state in {'READY', 'CONFLICT'}:
            state = 'CONFLICT' if any(row.get('conflicts') for row in relevant) else 'READY'
    elif method == 'prices' and isinstance(data, list):
        # Statement valuation consumes close/date and trust; a changed open/volume
        # cannot retrospectively change the original execution or require revaluation.
        fields = {'code', 'date', 'close', 'conflicts'}
        data = [{key: value for key, value in row.items() if key in fields} for row in data]
    projected = _semantic(data)
    if isinstance(projected, list):
        projected = sorted(projected, key=canonical)
    return {'state': state, 'data': projected, 'issues': _semantic(issues)}


def _previous_events(statement, code):
    queries = statement.get('data_evidence', ())
    if isinstance(queries, str):
        queries = json.loads(queries)
    matches = [item['result'] for item in queries if item['method'] == 'events'
               and item['kwargs'].get('code') == code]
    return matches[0] if len(matches) == 1 else None


def _same_unimplemented_proposal(old, new, day, case_codes):
    # Values passed here are detached semantic copies, never the stored originals.
    record = new.get('record_date')
    if (not isinstance(record, str) or old.get('record_date') is not None or record <= day
            or old.get('code') in case_codes or old.get('kind') != 'DISTRIBUTION'
            or old.get('status') != 'PROPOSED' or new.get('status') != 'PROPOSED'
            or old.get('terms_ready') is not True or old.get('tax_conflicts') or new.get('tax_conflicts')
            or event_accounting_scope(old, day) != 'OBSERVE' or event_accounting_scope(new, day) != 'OBSERVE'):
        return False
    unknown = old.get('unknown_fields')
    if (not isinstance(unknown, list) or unknown.count('record_date') != 1
            or new.get('unknown_fields') != [key for key in unknown if key != 'record_date']):
        return False
    new['record_date'] = None
    new['unknown_fields'] = unknown
    previous_evidence, current_evidence = old.get('evidence', []), new.get('evidence', [])
    if (not isinstance(previous_evidence, list) or not isinstance(current_evidence, list)
            or len(previous_evidence) != len(current_evidence)):
        return False
    for previous, current in zip(previous_evidence, current_evidence, strict=True):
        if not isinstance(previous, dict) or not isinstance(current, dict):
            return False
        before, after = previous.get('terms'), current.get('terms')
        if (isinstance(before, dict) and isinstance(after, dict) and 'record_date' in before
                and before['record_date'] is None and after.get('record_date') == record):
            after['record_date'] = None
    return old == new


def _coverage_query(statement, code, session):
    queries = statement.get('data_evidence', ())
    if isinstance(queries, str):
        queries = json.loads(queries)
    found = [item for item in queries if item['method'] == 'event_coverage' and item['kwargs'].get('code') == code
             and isinstance(item['kwargs'].get('start'), str) and isinstance(item['kwargs'].get('end'), str)
             and item['kwargs']['start'] <= session <= item['kwargs']['end']]
    return found[0] if len(found) == 1 else None


def proposal_coverage(previous, current, code, day):
    """Check actual market coverage at both cutoffs for the dates and issuer being reused."""
    def identity(result):
        data = result.get('data') if isinstance(result, dict) else None
        if (not isinstance(data, dict) or result.get('state') != 'READY' or result.get('issues') != []
                or data.get('code') != code or data.get('complete') is not True
                or data.get('purpose') != 'events' or not data.get('scope')
                or type(data.get('complex_action_absence_proved')) is not bool
                or not isinstance(data.get('start'), str) or not isinstance(data.get('end'), str)
                or not data['start'] <= day <= data['end']):
            return None
        return data['scope'], data.get('complex_action_absence_proved')
    expected = identity(previous)
    return expected is not None and expected == identity(current)


def _completed_proposal_terms(old, new, day, case_codes):
    terms = {'cash_per_share', 'bonus_per_share', 'capital_per_share'}
    dates = {'record_date', 'ex_date', 'payment_date', 'share_listing_date'}
    if (old.get('code') in case_codes or not old.get('code') or not old.get('proposal_date')
            or any(row.get('kind') != 'DISTRIBUTION' or row.get('status') != 'PROPOSED'
                   or row.get('conflicts') != [] or row.get('tax_conflicts') != []
                   or not isinstance(row.get('tax_facts'), dict) or not row['tax_facts']
                   or any(key not in row or row[key] is not None for key in dates)
                   or event_accounting_scope(row, day) != 'OBSERVE' for row in (old, new))
            or old.get('terms_ready') is not False or new.get('terms_ready') is not True):
        return False
    filled = {key for key in terms if key in old and old[key] is None and new.get(key) is not None}
    if not filled or any(key not in new or new[key] is None or Decimal(new[key]) < 0 for key in terms):
        return False
    if (not isinstance(old.get('unknown_fields'), list) or not filled <= set(old['unknown_fields'])
            or new.get('unknown_fields') != [key for key in old['unknown_fields'] if key not in filled]):
        return False
    evidence = old.get('evidence')
    if not isinstance(evidence, list) or not evidence or not isinstance(new.get('evidence'), list):
        return False
    if len(evidence) != len(new['evidence']):
        return False
    for before, after in zip(evidence, new['evidence'], strict=True):
        if not isinstance(before, dict) or not isinstance(after, dict) or not before.get('event_id'):
            return False
        previous, current = before.get('terms'), after.get('terms')
        if not isinstance(previous, dict) or not isinstance(current, dict):
            return False
        for key in filled:
            if key not in previous or previous[key] is not None or current.get(key) != new[key]:
                return False
            current[key] = None
    # Ignore only presentation of the newly published terms; preserve aliases,
    # coverage, every tax fact, readiness, identities and all other source fields.
    presentation = {'published_date', 'source_plan', 'inference_basis', 'inferred_fields'}
    excluded = presentation | filled | {'terms_ready', 'unknown_fields'}
    return {k: v for k, v in old.items() if k not in excluded} == {
        k: v for k, v in new.items() if k not in excluded}


def future_proposal_date_only(previous, current, day, scope):
    return observation_proposal_change_only(previous, current, day, scope, allow_terms=False)


def _future_implementation(previous, current, day, scope):
    """Pair exactly one superseded proposal with a later ordinary cash implementation."""
    earlier, latest = previous['data'], current['data']
    if any(not isinstance(r, dict) or not r.get('event_id') for r in [*earlier, *latest]):
        return False
    old_ids, new_ids = ({r['event_id'] for r in rows} for rows in (earlier, latest))
    removed = [r for r in earlier if r['event_id'] not in new_ids]
    added = [r for r in latest if r['event_id'] not in old_ids]
    if len(removed) != 1 or len(added) != 1 or len(old_ids) != len(earlier) or len(new_ids) != len(latest):
        return False
    old, new = removed[0], added[0]
    key = old.get('code'), old.get('proposal_date'), old.get('provider')
    if (not all(key) or key[0] in scope[1]
            or old.get('status') != 'PROPOSED' or new.get('status') != 'IMPLEMENTED'
            or any(sum((r.get('code'), r.get('proposal_date'), r.get('provider')) == key for r in rows) != 1
                   for rows in (earlier, latest)) or key != (new.get('code'), new.get('proposal_date'), new.get('provider'))):
        return False
    dates = ('record_date', 'ex_date', 'payment_date', 'share_listing_date')
    if (any(old.get(k) is not None for k in dates) or not new.get('record_date') or not new.get('ex_date')
            or not new.get('published_date') or not day < new['published_date'] <= new['record_date'] < new['ex_date']
            or any(new.get(k) and new[k] < new['ex_date'] for k in dates[2:])):
        return False
    for row in (old, new):
        if (row.get('kind') != 'DISTRIBUTION' or row.get('conflicts') != [] or row.get('tax_conflicts') != []
                or row.get('terms_ready') is not True or not row.get('tax_facts')
                or row.get('bonus_per_share') != '0' or row.get('capital_per_share') != '0'
                or not row.get('cash_per_share') or row.get('proposal_date_candidates')
                or set(row.get('unknown_fields') or ()) != {k for k in dates if row.get(k) is None}):
            return False
    def comparable(row):
        value = _semantic(row)
        for k in (*dates, 'published_date', 'event_id', 'status', 'source_plan', 'unknown_fields'):
            value.pop(k, None)
        for evidence in value.get('evidence', []):
            evidence.pop('event_id', None)
            for k in dates:
                evidence['terms'].pop(k, None)
        return value
    if not old.get('evidence') or not new.get('evidence') or comparable(old) != comparable(new):
        return False
    def other_facts(result, excluded):
        return _projection('events', {**result, 'data': [
            r for r in result['data'] if r['event_id'] != excluded]}, day, scope)
    return other_facts(previous, old['event_id']) == other_facts(current, new['event_id'])


def observation_proposal_change_only(previous, current, day, scope, *, allow_terms=True, coverage=None):
    """Prove a source clarification cannot change this account/day's financial obligations."""
    if not scope or not isinstance(previous, dict) or not isinstance(current, dict):
        return False
    if any(r.get('state') != 'READY' or r.get('issues') != [] or not isinstance(r.get('data'), list)
           for r in (previous, current)):
        return False
    def keyed(result):
        by_id = {}
        for row in result['data']:
            if not isinstance(row, dict):
                return {}
            key = row.get('event_id')
            if not isinstance(key, str) or not key or key in by_id:
                return {}
            by_id[key] = row
        return by_id
    earlier, latest = keyed(previous), keyed(current)
    if earlier.keys() != latest.keys() and allow_terms and coverage is not None:
        return _future_implementation(previous, current, day, scope) and coverage()
    if (not earlier or earlier.keys() != latest.keys() or not any(
            (old.get('record_date') is None and latest[key].get('record_date'))
            or (allow_terms and old.get('terms_ready') is False and latest[key].get('terms_ready') is True)
            for key, old in earlier.items())):
        return False
    clarified = False
    terms_changed = False
    for key, row in earlier.items():
        try:
            old, new = _semantic(row), _semantic(latest[key])
        except (LedgerError, InvalidOperation, ValueError, TypeError):
            return False  # The normal financial comparison retains its strict diagnostic.
        if old == new:
            continue
        # Another member can have refreshed raw source wording or inference notes with
        # the same published financial projection. Require all its consumed fields,
        # including fiscal warnings and identity aliases, to remain equal.
        fields = EVENT_FIELDS | {'event_ids', 'tax_conflicts', 'tax_issues', 'tax_readiness'}
        if all((field in old, old.get(field)) == (field in new, new.get(field)) for field in fields):
            continue
        if old.get('record_date') is None and new.get('record_date') is not None:
            equal = _same_unimplemented_proposal(old, new, day, scope[1])
        else:
            try:
                equal = allow_terms and _completed_proposal_terms(old, new, day, scope[1])
            except (InvalidOperation, ValueError, TypeError, KeyError, AttributeError):
                return False
            terms_changed |= equal
        if not equal:
            return False
        clarified = True
    return clarified and (not terms_changed or coverage is not None and coverage())


def _unchanged_event_conflict(method, unchanged, result, dependency):
    # Only an already published, fully explained dividend conflict can prove
    # absence of a new restatement. The event itself remains conflicted.
    if (method != 'events' or result['state'] != 'CONFLICT' or not unchanged
            or not dependency or dependency.get('state') != 'READY' or not dependency.get('files')
            or not isinstance(result.get('data'), list)):
        return False
    conflicts = [row for row in result['data'] if row.get('conflicts')]
    issues = result['issues']
    return (bool(conflicts) and len(issues) == len(conflicts)
            and all(isinstance(row.get('event_id'), str) and row['event_id']
                    and row['conflicts'] == ['CONFLICT_CASH_PER_SHARE'] for row in conflicts)
            and sorted(canonical(issue) for issue in issues) == sorted(canonical({
                'kind': 'EVENT_CONFLICT', 'event_id': row['event_id'], 'details': row['conflicts'],
            }) for row in conflicts))


class StatementInputsMixin:
    @contextmanager
    def statement_input_review_scope(self):
        """Disposable immutable projections for one workflow call, never due/finance results.

        All market fingerprints, current statement bytes, transaction state and
        cutoffs remain fresh. Nested calls get their own scope; no cache escapes
        this ledger instance, market adapter, account, or context lifetime.
        """
        scope = {'owner': self, 'market': self.market, 'values': {}, 'bytes': 0,
                 'thread': get_ident(), 'closed': False, 'disabled': False,
                 'metrics': {'hits': 0, 'entries': 0, 'bytes': 0, 'disabled': False}}
        token = _REVIEW_SCOPE.set(scope)
        try:
            yield scope['metrics']
        finally:
            _REVIEW_SCOPE.reset(token)
            scope['closed'] = True
            scope['values'].clear()

    def _statement_input_changes(self, tx, day, cutoff, *, persist_review=False,
                                 reuse_dependencies=None):
        began = monotonic()
        scope = _REVIEW_SCOPE.get()
        if scope is not None and (scope['owner'] is not self or scope['market'] is not self.market
                or scope['closed'] or scope['thread'] != get_ident()):
            scope = None
        validator = verification_identity()
        owner = tx.account_id
        proposal_scope = proposal_comparison_scope(tx)
        feed = getattr(self.market, 'statement_changes', None) if scope is not None else None
        index, delta, selected = None, None, None
        dirty_statements = set()
        binding = {'index_format': 4, 'validator': validator, 'account_id': owner,
                   'activation': proposal_scope[0], 'case_codes': sorted(proposal_scope[1]),
                   'first_acquired': dict(proposal_scope[2])}
        if callable(feed):
            info = self.settings.database.stat()
            binding['ledger_identity'] = [info.st_dev, info.st_ino]
            binding['schema_generation'] = tx.db.execute('PRAGMA schema_version').fetchone()[0]
            ledger_position = tx.db.execute('SELECT COALESCE(MAX(rowid), 0) FROM daily_nav').fetchone()[0]
            path = _review_index(self.root, owner)
            index = _load_index(path, binding)
            if index and (index['through'] > day or index['ledger_position'] > ledger_position):
                index = None
            delta = feed(index['token'] if index else None, knowledge_cutoff=cutoff)
            if index and delta and delta['changes'] is not None:
                selected = _changed_sessions(index, delta['changes'])
                if selected is not None and (ledger_position > index['ledger_position']
                                             or day > index['through']):
                    # Published revisions are appended. A later business day or
                    # ordinary account revision does not discard reviewed history.
                    dirty = tx.select('daily_nav', fields=('session',),
                        ranges={'rowid': {'gt': index['ledger_position']}, 'session': {'lte': day}},
                        limit=301)
                    if day > index['through']:
                        dirty += tx.select('daily_nav', fields=('session',),
                            ranges={'session': {'gt': index['through'], 'lte': day}}, limit=301)
                    dirty_statements = {row['session'] for row in dirty}
                    selected.update(dirty_statements)
                    if len(dirty) > 300 or len(selected) > 300:
                        selected = None
                if selected is not None and index['days']:
                    # Continue checking original historical evidence with a fixed
                    # amount of extra work per refresh, even on a quiet market.
                    selected.add(index['days'][index['roll'] % len(index['days'])])
        statements = {}
        if selected is None or selected:
            rows = tx.select('daily_nav', fields=('id', 'session', 'statement_revision',
                'knowledge_cutoff', 'data_evidence'), ranges={'session': {'lte': day}},
                in_values={'session': tuple(sorted(selected))} if selected is not None else None,
                decode_json=False)
            for row in rows:
                if row['statement_revision'] > statements.get(row['session'], {}).get('statement_revision', 0):
                    statements[row['session']] = row
        if reuse_dependencies is not None:
            reuse_dependencies['complete'] = bool(statements)
        if selected is not None and set(statements) != selected:
            raise LedgerError('INTEGRITY_ERROR', '账单复查索引与已发布日期不一致')
        cache, changes = {}, []
        dependencies, price_ranges, calendar_ranges = {}, {}, {}
        for session, statement in sorted(statements.items()):
            if session > day:
                continue
            if cutoff < aware_time(statement['knowledge_cutoff']):
                raise LedgerError('INVALID_INPUT', '复查截止不能早于已发布账单知识时点')
            queries = _statement_queries(statement, session, scope, owner, validator, proposal_scope)
            for method, encoded_kwargs, before in queries:
                fresh_kwargs = {**json.loads(encoded_kwargs), 'knowledge_cutoff': cutoff.isoformat()}
                if selected is None or session in dirty_statements:
                    if method == 'prices':
                        price_ranges.setdefault(fresh_kwargs['code'], set()).add((
                            session, fresh_kwargs.get('start') or '', fresh_kwargs.get('end') or ''))
                    elif method in {'events', 'event_coverage'}:
                        dependencies.setdefault(fresh_kwargs['code'], set()).add(session)
                    elif method == 'calendar':
                        calendar_ranges.setdefault(session, fresh_kwargs.get('start') or '')
                    elif method == 'calendar_operation':
                        prior = json.loads(before)
                        candidate = (prior['data'] if prior['state'] == 'READY'
                                     and isinstance(prior['data'], str) else '')
                        calendar_ranges[session] = min(calendar_ranges.get(session, session), candidate)
                key = canonical({'method': method, 'kwargs': fresh_kwargs})
                if key not in cache:
                    try:
                        dependency = None
                        dependency_reader = getattr(self.market, 'statement_input_dependencies', None)
                        fingerprinter = (dependency_reader if reuse_dependencies is not None
                                         and callable(dependency_reader) else
                                         getattr(self.market, 'statement_input_fingerprint', None))
                        if callable(fingerprinter):
                            dependency = fingerprinter(method, fresh_kwargs)
                            if dependency.get('state') == 'CORRUPT':
                                raise LedgerError('INTEGRITY_ERROR', '账单输入依赖缺失或损坏',
                                                  method=method, session=session)
                        if reuse_dependencies is not None and reuse_dependencies['complete']:
                            files = dependency.get('files') if dependency else None
                            collected = reuse_dependencies['files']
                            if (files is None or len(collected.keys() | files.keys()) > 4096
                                    or any(name in collected and collected[name] != stamp
                                           for name, stamp in files.items())):
                                reuse_dependencies['complete'] = False
                            else:
                                collected.update(files)
                        receipt_id = None
                        if dependency and dependency.get('state') == 'READY':
                            # Coverage checks raw leaf times; event batches can bind
                            # future members filtered by cutoff. Their unchanged file
                            # fingerprints alone do not prove identical query results.
                            query = (fresh_kwargs if method in {'events', 'event_coverage'} else
                                {k: v for k, v in fresh_kwargs.items() if k != 'knowledge_cutoff'})
                            receipt_id = digest({'kind': 'statement_query',
                                'validator': validator, 'method': method, 'query': query,
                                'dependency': dependency['fingerprint']})
                        cache[key] = {'receipt_id': receipt_id, 'dependency': dependency,
                                      'result': None}
                    except Exception as exc:
                        raise LedgerError('INTEGRITY_ERROR', '账单输入公开查询不可用',
                                          method=method, session=session) from exc
                query = cache[key]
                after_key = ('projection', owner, query['receipt_id'], session, proposal_scope)
                after = (_review_get(scope, after_key) if query['receipt_id'] else None)
                if after is None:
                    current = self._statement_query_result(query, method, fresh_kwargs, session)
                    after = canonical(_projection(method, current, session, proposal_scope))
                    if query['receipt_id']:
                        _review_put(scope, after_key, after, len(after.encode('utf-8')) + len(str(after_key)))
                if reuse_dependencies is not None and reuse_dependencies['complete']:
                    projected = json.loads(after)
                    if projected['state'] != 'READY':
                        if _unchanged_event_conflict(method, before == after, projected, query['dependency']):
                            reuse_dependencies['unchanged_event_conflict'] = True
                        else:
                            reuse_dependencies['complete'] = False
                if before != after:
                    current = self._statement_query_result(query, method, fresh_kwargs, session)
                    if method == 'events':
                        code = fresh_kwargs['code']
                        def unchanged_coverage():
                            prior = _coverage_query(statement, code, session)
                            if prior is None:
                                return False
                            kwargs = {**prior['kwargs'], 'knowledge_cutoff': cutoff.isoformat()}
                            query_key = canonical({'method': 'event_coverage', 'kwargs': kwargs})
                            page = cache.get(query_key, {'result': None, 'receipt_id': None})
                            ready = proposal_coverage(prior['result'],
                                self._statement_query_result(page, 'event_coverage', kwargs, session), code, session)
                            if ready:
                                emit_event('workflow.proposal_review', account_id=owner, session=session,
                                    security_code=code, statement_revision=statement['statement_revision'],
                                     reason=('FUTURE_IMPLEMENTATION_NO_PAST_RIGHT' if
                                         {r['event_id'] for r in previous['data']} != {r['event_id'] for r in current['data']}
                                         else 'UNIMPLEMENTED_PROPOSAL_TERMS_EQUIVALENT'), observed_at=cutoff.isoformat(),
                                    previous_evidence_sha256=digest(previous), current_evidence_sha256=digest(current))
                            return ready
                        previous = _previous_events(statement, code)
                        if observation_proposal_change_only(previous, current, session, proposal_scope,
                                                           coverage=unchanged_coverage):
                            continue
                    changes.append({'session': session,
                        'statement_revision': statement['statement_revision'], 'method': method,
                        'before_hash': _encoded_hash(before), 'after_hash': _encoded_hash(after),
                        'data_evidence': {'method': method, 'kwargs': fresh_kwargs, 'result': current}})
        affected = min((row['session'] for row in changes), default=None)
        if not changes and delta and persist_review:
            final = feed(delta['token'], knowledge_cutoff=cutoff)
            if final and final['token'] == delta['token']:
                if selected is not None:
                    if dirty_statements:
                        for code, days in index['codes'].items():
                            dependencies.setdefault(code, set()).update(set(days) - dirty_statements)
                        for code, ranges in index['prices'].items():
                            price_ranges.setdefault(code, set()).update(
                                tuple(row) for row in ranges if row[0] not in dirty_statements)
                        calendar_ranges = {**{d: value for d, value in index['calendar'].items()
                                              if d not in dirty_statements}, **calendar_ranges}
                    else:
                        dependencies, price_ranges, calendar_ranges = (
                            index['codes'], index['prices'], index['calendar'])
                body = {'binding': binding, 'token': delta['token'],
                        'through': day, 'ledger_position': ledger_position,
                        'days': (sorted(statements) if selected is None else
                                 sorted(set(index['days']) | dirty_statements)),
                        'codes': {code: sorted(days) for code, days in dependencies.items() if days},
                        'prices': {code: sorted(ranges) for code, ranges in price_ranges.items() if ranges},
                        'calendar': calendar_ranges,
                        'roll': 0 if selected is None else index['roll'] + 1}
                try:
                    if len(canonical(body).encode('utf-8')) < _INDEX_LIMIT - 1024:
                        write_json(path, {'body': body, 'sha256': digest(body)})
                except (OSError, ValueError):
                    pass
        if selected is not None:
            review_reason = 'INCREMENTAL_REVIEW'
        elif index is None:
            review_reason = 'NO_CURRENT_INDEX'
        else:
            review_reason = 'FULL_COMPARISON_REQUIRED'
        emit_event('workflow.statement_review', account_id=owner, session=day, reason=review_reason,
                   reviewed_dates=len(statements), changed=bool(changes),
                   active_ms=round((monotonic() - began) * 1000))
        return {'state': 'CHANGED' if changes else 'READY', 'session': day,
                'knowledge_cutoff': cutoff.isoformat(), 'affected_from': affected,
                'affected_through': (max((*index['days'], *statements)) if selected is not None else max(statements))
                if affected else None,
                'changes': changes, 'read_only': True}

    def _statement_query_result(self, query, method, kwargs, session):
        if query['result'] is None:
            try:
                receipt_id = query['receipt_id']
                # Time-sensitive proofs are useful only inside this call's
                # bounded scope. Do not read old cross-cutoff receipts or write
                # one disposable file for every moving clock instant.
                persistent = method not in {'events', 'event_coverage'}
                proof = _receipt(self.root, receipt_id) if receipt_id and persistent else None
                if proof and proof.get('kind') == 'statement_query' and isinstance(proof.get('result'), dict):
                    current = proof['result']
                    _metric('cache_hits')
                else:
                    current = getattr(self.market, method)(**kwargs).as_dict()
                    _metric('full_checks')
                    if receipt_id and persistent and current.get('state') != 'CORRUPT':
                        _save_receipt(self.root, receipt_id, kind='statement_query',
                            dependency_fingerprint=query['dependency']['fingerprint'], result=current)
            except Exception as exc:
                raise LedgerError('INTEGRITY_ERROR', '账单输入公开查询不可用',
                                  method=method, session=session) from exc
            if current.get('state') == 'CORRUPT':
                raise LedgerError('INTEGRITY_ERROR', '账单输入原件损坏', method=method, session=session)
            query['result'] = current
        return query['result']

    def statement_input_changes(self, account_id, session, *, knowledge_cutoff=None,
                                reuse_dependencies=None):
        day = session_date(session)
        now = self._now()
        cutoff = aware_time(knowledge_cutoff) if knowledge_cutoff is not None else now
        if cutoff > now:
            raise LedgerError('INVALID_INPUT', '复查截止不能晚于实际处理时点')
        return self._read(account_id, lambda tx: self._statement_input_changes(
            tx, day, cutoff, reuse_dependencies=reuse_dependencies))

    def refresh_statement_inputs(self, account_id, payload, *, operation_id, expected_revision):
        payload = dict(payload)
        if set(payload) - {'session', 'knowledge_cutoff'}:
            raise LedgerError('INVALID_INPUT', '输入复查仅接受日期与知识截止，不接受外部变化结论')
        day = session_date(payload['session'])
        now = self._now()
        cutoff = aware_time(payload.get('knowledge_cutoff', now.isoformat()))
        if cutoff > now:
            raise LedgerError('INVALID_INPUT', '复查截止不能晚于实际处理时点')

        def refresh(tx):
            result = self._statement_input_changes(tx, day, cutoff, persist_review=True)
            affected, through = result['affected_from'], result['affected_through']
            if affected is None:
                return {'state': 'ALREADY_APPLIED', 'changed': False, 'session': day}
            previous, previous_through = tx.state.get('restate_from'), tx.state.get('restate_through')
            if previous and previous <= affected and previous_through and previous_through >= through:
                return {'state': 'ALREADY_APPLIED', 'changed': True,
                        'restate_from': previous, 'restate_through': previous_through, 'session': day}
            self._mark_restatement(tx, affected)
            # Invalidation also covers a fully published provisional history whose
            # accounting watermark has not advanced to the newly changed session.
            tx.state['restate_from'] = min(tx.state.get('restate_from') or affected, affected)
            tx.state['restate_through'] = max(tx.state.get('restate_through') or through, through)
            proof = document(self.root, 'statement-inputs', {
                'schema_version': 1, 'account_id': tx.account_id,
                'knowledge_cutoff': cutoff.isoformat(), 'affected_from': affected,
                'affected_through': through, 'changes': result['changes']})
            for session in sorted({row['session'] for row in tx.select(
                    'daily_nav', fields=('session',), ranges={'session': {'gte': affected, 'lte': through}})}):
                if affected <= session <= through:
                    identity = f'statement-inputs:{session}:{proof["content_hash"]}'
                    tx.append('job_runs', identity, {'kind': 'RESTATE_SESSION', 'session': session,
                        'status': 'WAITING_DATA', 'reason': 'STATEMENT_INPUT_CHANGED',
                        'knowledge_cutoff': cutoff.isoformat(), 'document': proof})
            return {'state': 'APPLIED', 'changed': True, 'session': day,
                    'restate_from': tx.state['restate_from'],
                    'restate_through': tx.state['restate_through'], 'change_count': len(result['changes'])}

        return self._mutate(account_id, operation_id, payload, expected_revision, day, refresh)
