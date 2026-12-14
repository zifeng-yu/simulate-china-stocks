"""A bounded display projection, separate from workflow execution and financial audit."""

import json
import os
import re
import stat
import subprocess
from datetime import date, datetime, time
from functools import lru_cache
from uuid import UUID
from zoneinfo import ZoneInfo

from china_stock_sim.common.strategy_four_runtime import options
from china_stock_sim.ledger.monitoring import MAX_ACCOUNTS, read_runtime_facts
from china_stock_sim.market.calendar import TradingCalendar
from china_stock_sim.market.contracts import aware_time
from china_stock_sim.market.service import MarketDataService

from .evening_history import MAX_TARGETS, read_outcomes
from .planning import automatic_window, evening_due_at, plan_schedule
from .state import WorkflowJournal

TZ = ZoneInfo('Asia/Shanghai')
PHASES = {'calendar', 'data', 'month_end', 'input_review', 'recovery', 'settlement',
          'entitlements_before', 'execution', 'entitlements_after', 'close',
          'report_daily', 'plan', 'report_plan', 'backup', 'strategy_four'}
TITLES = {'morning_plan': '盘前计划', 'data': '日终数据准备', 'month_end': '月末换池及补缺',
          'input_review': '迟到输入复查', 'settlement': '权益、撮合与日结',
          'report_daily': '日结后报告', 'next_plan': '下一交易日计划',
          'report_plan': '规划后报告', 'backup': '备份预检及归档',
          'calendar': '交易日历', 'recovery': '历史恢复', 'plan': '策略规划',
          'entitlements_before': '交易前权益', 'execution': '原计划撮合',
          'entitlements_after': '交易后权益及税款', 'close': '日结', 'strategy_four': '策略四'}
LABELS = {'SCHEDULED': '待时', 'PENDING': '等待处理', 'WAITING_UPSTREAM': '等待上游',
          'RUNNING': '运行中', 'COMPLETE': '已完成', 'WAITING_DATA': '等待数据',
          'COOLDOWN': '冷却中', 'FAILED': '失败', 'INTERRUPTED': '运行中断',
          'DISABLED': '已禁用', 'NOT_REQUIRED': '无需执行', 'UNKNOWN': '状态待确认',
          'MISSED': '已过计划截止', 'MAINTENANCE': '维护中'}
STRATEGIES = {'S1': 's1', 'S1-LT': 's1_lt', 'LLM-Daily': 'llm'}
MAX_PHASES = 2000
REUSED = {'COMPLETE_BACKUP_ALREADY_EXISTS', 'CURRENT_REPORT_ALREADY_PUBLISHED',
          'ALREADY_FROZEN', 'FROZEN_PLAN_EXISTS', 'UNCHANGED', 'ALREADY_APPLIED'}


def _text(value, limit=160):
    if not isinstance(value, str):
        return None
    # Do not serialize arbitrary errors, endpoint credentials, or private paths.
    if re.search(r'(?i)(https?://|bearer\s|sk-[\w-]+|api[_-]?key|/Users/|/home/|Traceback)', value):
        return '内容已隐藏'
    return ''.join(c for c in value if c.isprintable())[:limit]


def _day(value):
    try:
        return value if isinstance(value, str) and date.fromisoformat(value).isoformat() == value else None
    except ValueError:
        return None


def _instant(value):
    try:
        return aware_time(value).astimezone(TZ) if value is not None else None
    except (TypeError, ValueError, AttributeError):
        return None


def _iso(value):
    parsed = _instant(value)
    return parsed.isoformat() if parsed else None


def _at(day, value):
    return datetime.combine(date.fromisoformat(day), time.fromisoformat(value), TZ) if day else None


def _view(state, detail='', **extra):
    return {'state': state, 'label': LABELS.get(state, LABELS['UNKNOWN']),
            'detail': detail, 'started_at': None, 'finished_at': None,
            'next_retry_at': None, **extra}


def _reason(value):
    return value if isinstance(value, str) and re.fullmatch(r'[A-Z][A-Z0-9_]{0,95}', value) else None


def _disclosure_progress(value):
    """Project only public directory dates and provider-issued announcement identities."""
    out = {}
    windows = value.get('missing_windows')
    if isinstance(windows, list):
        out['missing_windows'] = [{'market': row['market'], 'date': row['date']}
                                  for row in windows[:64] if isinstance(row, dict)
                                  and row.get('market') in ('SH', 'SZ') and _day(row.get('date'))]
    documents = value.get('missing_documents')
    if isinstance(documents, list):
        out['missing_documents'] = [row for row in documents[:40]
            if isinstance(row, list) and len(row) == 2 and all(isinstance(v, str) for v in row)
            and re.fullmatch(r'(?:SH|SZ)[0-9]{6}', row[0])
            and re.fullmatch(r'(?:(?:cn|szse):[0-9]{1,80}|sse:[0-9a-f]{64})', row[1])]
    for key in ('remaining_directory_requests', 'remaining_seconds', 'remaining_pdf_requests',
                'remaining_pdf_bytes', 'remaining_market_requests', 'candidate_count', 'document_count'):
        if type(value.get(key)) is int and value[key] >= 0:
            out[key] = value[key]
    for key in ('last_progress_at', 'next_retry_at'):
        if stamp := _iso(value.get(key)):
            out[key] = stamp
    for key in ('source_status', 'source_cooldowns'):
        data = value.get(key)
        if isinstance(data, dict):
            validate = _iso if key == 'source_cooldowns' else _reason
            out[key] = {s: validate(v) for s, v in data.items()
                        if s in ('cninfo', 'sse', 'szse') and validate(v)}
    pages = value.get('pages')
    if isinstance(pages, list):
        out['pages'] = [{'scope': p['scope'], 'source': p['source'], 'processed': p['processed'],
                         'expected': p.get('expected')} for p in pages[:64] if isinstance(p, dict)
                        and p.get('source') in ('cninfo', 'sse', 'szse')
                        and type(p.get('processed')) is int
                        and (p.get('expected') is None or type(p['expected']) is int)
                        and isinstance(p.get('scope'), list) and len(p['scope']) == 3
                        and re.fullmatch(r'(?:SH|SZ)(?:[0-9]{6})?', str(p['scope'][0]))
                        and all(_day(d) for d in p['scope'][1:])]
    remaining = value.get('remaining_batches')
    if type(remaining) is int and 0 <= remaining <= 2:
        out['remaining_batches'] = remaining
    for key in ('wake_condition', 'prewarm_state', 'blocker', 'failure_code'):
        if token := _reason(value.get(key)):
            out[key] = token
    return out


def _result(value):
    value = value if isinstance(value, dict) else {}
    out = {key: _reason(value.get(key)) for key in ('state', 'status', 'reason')}
    out['next_retry_at'] = _iso(value.get('next_retry_at'))
    out['completion'] = value.get('completion') if type(value.get('completion')) is bool else None
    for key in ('elapsed_ms', 'requests_this_run', 'directories_complete', 'directories_required'):
        if type(value.get(key)) is int and value[key] >= 0:
            out[key] = value[key]
    counts = value.get('request_counts')
    if isinstance(counts, dict):
        out['request_counts'] = {k: counts[k] for k in ('dispatched', 'succeeded', 'failed', 'budget_paused')
                                 if type(counts.get(k)) is int and counts[k] >= 0}
    if isinstance(value.get('issue_counts'), dict):
        out['issue_counts'] = {k: v for k, v in value['issue_counts'].items()
                               if _reason(k) and type(v) is int and v > 0}
    phase = value.get('verification_phase')
    if phase in {'core', 'members', 'strategy', 'closure', 'final', 'complete', 'cached'}:
        out['verification_phase'] = phase
    raw = value.get('verification_progress')
    if isinstance(raw, dict):
        progress = {k: raw[k] for k in ('units_this_call', 'units_completed', 'units_reused')
                    if type(raw.get(k)) is int and raw[k] >= 0}
        for key in ('slice_elapsed_seconds', 'checkpoint_seconds'):
            ms = raw.get(key.replace('_seconds', '_ms'))
            number = str(ms / 1000) if type(ms) is int and 0 <= ms < 10**11 else str(raw.get(key, ''))
            if re.fullmatch(r'[0-9]{1,8}(?:\.[0-9]{1,6})?', number):
                progress[key] = number
        if reason := _reason(raw.get('invalidation')):
            progress['invalidation'] = reason
        if re.fullmatch('[0-9a-f]{64}', str(raw.get('dependency_id', ''))):
            progress['dependency_id'] = raw['dependency_id']
        out['verification_progress'] = progress
    for key in ('collection_state', 'collection_reason'):
        if token := _reason(value.get(key)):
            out[key] = token
    out['reasons'] = [_reason(row.get('kind')) for row in value.get('reasons', [])[:8]
                      if isinstance(row, dict) and _reason(row.get('kind'))] if isinstance(
                          value.get('reasons'), list) else []
    out['published'] = [{key: row[key] for key in ('account_id', 'report_revision')
                        if key in row and (key == 'account_id' and isinstance(row[key], str)
                                           or key != 'account_id' and type(row[key]) is int)}
                       for row in value.get('published', [])[:MAX_ACCOUNTS]
                       if isinstance(row, dict)] if isinstance(value.get('published'), list) else []
    return out


def _probe(pid):
    try:
        from .process import probe_process
        return probe_process(pid)
    except (ImportError, OSError, ValueError):
        return {'state': 'UNKNOWN', 'birth': None}


def _invocation_events(settings, location, start, now, *, owner=None):
    if not isinstance(location, list) or len(location) != 2 or not start:
        return
    day, identity = location
    if not _day(day) or not isinstance(identity, str) or not re.fullmatch('[a-f0-9]{32}', identity):
        return
    try:
        from china_stock_sim.config import local_path
        relative = f'logs/runtime/{day}/{identity}.jsonl'
        if owner is None:
            path = local_path(settings.root, relative)
        else:
            from china_stock_sim.ledger.backup_links import owned_regular
            path = owned_regular(settings.root, relative)
            if not stat.S_ISREG(path.lstat().st_mode):
                return
        with path.open('rb') as stream:
            if owner is not None:
                stamp = os.fstat(stream.fileno())
                if not stat.S_ISREG(stamp.st_mode):
                    return
                header = json.loads(stream.readline(8192))
                if (header.get('event') != 'START' or header.get('sequence') != 1
                        or header.get('task') != 'workflow' or header.get('invocation_id') != identity
                        or (header.get('pid'), header.get('process_birth')) != owner
                        or not _instant(header.get('recorded_at')) <= start):
                    return
            stream.seek(0, 2)
            stream.seek(max(0, stream.tell() - 32768))
            tail = stream.read(32768)
            if owner is not None:
                after = path.lstat()
                if (not tail.endswith(b'\n') or (stamp.st_dev, stamp.st_ino, stamp.st_size, stamp.st_ctime_ns)
                        != (after.st_dev, after.st_ino, after.st_size, after.st_ctime_ns)):
                    return
            lines = tail.splitlines()
        for line in reversed(lines):
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                if owner is not None:
                    return
                continue
            if not isinstance(event, dict) or event.get('invocation_id') != identity:
                if owner is not None:
                    return
                continue
            at = _instant(event.get('recorded_at'))
            if at and start <= at <= now:
                yield event, at
            elif owner is not None:
                return
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        return


def _collection_activity(settings, location, start, now):
    categories = {'events': '公司事件', 'dividends': '分红', 'prices': '日行情',
                  'history': '历史行情', 'calendar': '交易日历', 'securities': '证券资料'}
    for event, at in _invocation_events(settings, location, start, now):
        if event.get('kind') == 'data_request' and event.get('category') in categories:
            return '最近请求' + categories[event['category']] + ' ' + at.astimezone(TZ).strftime('%H:%M:%S')
    return None


def active_delivery_verification(settings, journal, current, now):
    attempt = journal['runs'][current['run_id']]['attempts'][-1]
    location = attempt.get('metadata', {}).get('invocation')
    for event, at in _invocation_events(settings, location, _instant(current['started_at']), now):
        if event.get('event') == 'END':
            return None
        if (event.get('run_id') != current['run_id'] or event.get('task') != 'workflow'
                or event.get('stage') != 'backup.verify_delivery'):
            continue
        identity = event.get('backup_id')
        if event.get('event') != 'STAGE_START' or not isinstance(identity, str) or not re.fullmatch(
                'daily-workflow-[a-f0-9]{64}', identity):
            return None
        targets = [day for day, row in journal.get('evenings', {}).items()
                   if _day(day) and isinstance(row, dict) and isinstance(row.get('deliveries'), dict)
                   and identity in row['deliveries']]
        target = targets[0] if len(targets) == 1 else None
        label = '正在复验已封口备份 · ' + (target + ' · ' if target else '') + identity[-12:]
        return {'phase': 'backup_delivery_verification', 'label': label,
                'phase_started_at': at.isoformat(), 'backup_id': identity, 'backup_target': target}
    return None


def _current_run(journal, now, probe):
    empty = {'state': 'NOT_STARTED', 'phase': None, 'label': '尚无运行记录',
             'session': None, 'target_session': None, 'started_at': None,
             'finished_at': None, 'elapsed_seconds': None, 'run_id': None,
             'identity_verified': False}
    row = journal.get('runs', {}).get(journal.get('current'))
    if not row:
        if journal.get('current') is not None or journal.get('current_run') is not None or journal.get(
                'state') not in {None, 'NOT_STARTED'}:
            return {**empty, 'state': 'UNKNOWN', 'label': '流程记录缺少可确认的当前尝试'}
        return empty
    attempt = row.get('attempts', [])[-1] if row.get('attempts') else {}
    metadata = attempt.get('metadata', {})
    result = attempt.get('result') or {}
    start, finish = _instant(attempt.get('started_at')), _instant(attempt.get('finished_at'))
    state = attempt.get('state', 'UNKNOWN')
    if state not in {'RUNNING', 'COMPLETE', 'PARTIAL', 'FAILED', 'WAITING', 'INTERRUPTED', 'SKIPPED'}:
        state = 'UNKNOWN'
    verified = False
    if not start or start > now or finish and (finish < start or finish > now):
        state = 'UNKNOWN'
    elif state == 'RUNNING':
        birth = metadata.get('process_birth')
        if not isinstance(birth, str) or not birth or type(attempt.get('pid')) is not int:
            state = 'UNKNOWN'
        else:
            try:
                observed = probe(attempt['pid'])
            except Exception:
                observed = {}
            if observed.get('state') == 'DEAD' or observed.get('birth') and observed['birth'] != birth:
                state = 'INTERRUPTED'
            elif observed.get('state') == 'ALIVE' and observed.get('birth') == birth:
                verified = True
            else:
                state = 'UNKNOWN'
    elif not finish:
        state = 'UNKNOWN'
    return {**empty, 'state': state, 'label': LABELS.get(state, {
        'PARTIAL': '部分完成', 'WAITING': '等待处理', 'SKIPPED': '已跳过'}.get(state, '状态待确认')),
        'session': _day(metadata.get('business_session')) or _day(result.get('session')),
        'target_session': _day(metadata.get('target_session')) or _day(result.get('target_session')),
        'started_at': start.isoformat() if start else None,
        'finished_at': finish.isoformat() if finish else None,
        'elapsed_seconds': max(0, int(((finish or now) - start).total_seconds())) if start else None,
        'run_id': _text(row.get('run_id'), 80), 'identity_verified': verified,
        'run_outcome': _reason(result.get('run_outcome')), 'reason': _reason(result.get('reason')),
        'pending_count': result.get('pending_count') if type(result.get('pending_count')) is int else None,
        'pending_steps': [{'step': _text(r.get('step'), 128), 'reason': _reason(r.get('reason'))}
                          for r in (result.get('pending_steps') or [])[:16] if isinstance(r, dict)],
        'completed_with_s4_miss': state == 'COMPLETE' and result.get('reason') == 'COMPLETE_WITH_S4_MISSED_CUTOFF'}


def _previous_work_limit(previous, journal, now):
    if not previous or previous.get('exit_code') != 2 or previous.get('outcome') != 'WAITING':
        return
    run = journal.get('runs', {}).get(previous.get('run_id')) or {}
    attempts = run.get('attempts') or []
    attempt = attempts[-1] if attempts else {}
    invocation = (attempt.get('metadata') or {}).get('invocation')
    finish = _instant(attempt.get('finished_at'))
    end = _instant(previous.get('end'))
    if (not isinstance(invocation, list) or len(invocation) != 2 or invocation[1] != previous.get('id')
            or not finish or not end or not finish <= end <= now):
        return
    result = attempt.get('result') or {}
    steps = result.get('pending_steps') or []
    if (result.get('run_outcome') == 'WAITING' and result.get('budget_exhausted') is True
            and type(result.get('pending_count')) is int and result['pending_count'] == len(steps) and steps
            and all(isinstance(s, dict) and s.get('reason') == 'RUN_BUDGET_EXHAUSTED' for s in steps)):
        previous.update(budget_exhausted=True, pending_count=len(steps))


def _phase_rows(journal, current, now):
    from .trading_diagnostics import phase_fields

    rows = []
    for run_id, run in journal.get('runs', {}).items():
        for attempt_index, attempt in enumerate(run.get('attempts', [])):
            starts = {}
            for phase_index, value in enumerate(attempt.get('phases', [])):
                if not isinstance(value, dict) or value.get('phase') not in PHASES:
                    continue
                stamp = _instant(value.get('recorded_at'))
                if not stamp:
                    continue
                key = (value['phase'], _day(value.get('session')),
                       _day(value.get('target_session')), value.get('account_id'))
                if key[3] is not None and not isinstance(key[3], str):
                    continue
                state = value.get('state')
                if state == 'RUNNING':
                    starts[key] = stamp.isoformat()
                effective = state
                attempt_state = current['state'] if run_id == journal.get('current') and attempt is run.get(
                    'attempts', [])[-1] else attempt.get('state')
                if state == 'RUNNING' and attempt_state != 'RUNNING':
                    effective = 'INTERRUPTED' if attempt_state == 'INTERRUPTED' else 'UNKNOWN'
                if stamp > now:
                    effective = 'UNKNOWN'
                result = _result(value.get('result'))
                result.update(phase_fields(key[0], value.get('result')))
                if key[0] == 'input_review' and isinstance(value.get('result'), dict):
                    result['changed'] = value['result'].get('changed')
                if key[0] == 'strategy_four' and isinstance(value.get('result'), dict):
                    result.update(_disclosure_progress(value['result']))
                rows.append({'phase': key[0], 'session': key[1], 'target_session': key[2],
                    'account_id': key[3], 'state': effective, 'source_state': state,
                    'recorded_at': stamp.isoformat(),
                    'started_at': starts.get(key), 'finished_at': stamp.isoformat() if state != 'RUNNING' else None,
                    'result': result, 'run_id': run_id,
                    '_sequence': (attempt_index, phase_index)})
    rows.sort(key=lambda row: (_instant(row['recorded_at']), row['run_id'] == journal.get('current'),
                              row['_sequence']))
    return [r for r in rows[:-MAX_PHASES] if r['phase'] == 'strategy_four' or
            (r['phase'] == 'data' and (r['result'].get('event_conflict_summary') or
                                      r['result'].get('event_conflict_checked_codes')))] + rows[-MAX_PHASES:]


def _latest(rows, phase, day, *, target=None, account=None, exact_account=False):
    matches = (row for row in reversed(rows) if row['phase'] == phase and row['session'] == day
               and (target is None or row['target_session'] == target)
               and (row['account_id'] == account or not exact_account and row['account_id'] is None))
    latest = next(matches, None)
    if latest and account is not None and latest['account_id'] is None:
        return next((r for r in matches if r['account_id'] == account and r['run_id'] == latest['run_id']), latest)
    return latest


def _phase_view(row, now, *, fallback='PENDING'):
    if not row:
        return _view(fallback, '尚无本业务日可确认的阶段记录')
    result, state = row['result'], row['state']
    reason = result.get('reason')
    if result.get('state') in {'CONFIG_CHANGED', 'STALE_INPUT', 'MODEL_FAILED', 'INVALID', 'INTEGRITY_ERROR'}:
        state = 'FAILED'
    elif state == 'SKIPPED':
        state = ('COMPLETE' if reason in REUSED else 'DISABLED' if reason and reason.endswith('_DISABLED')
                 else 'NOT_REQUIRED' if reason in {'NO_ACTIVE_ACCOUNTS', 'NOT_MONTH_END',
                     'ACCOUNT_NOT_ACTIVATED', 'NOT_DUE', 'NO_WORK_REQUIRED'} else 'UNKNOWN')
    elif state == 'WAITING':
        retry = _instant(result.get('next_retry_at'))
        state = 'COOLDOWN' if retry and retry > now else 'WAITING_DATA'
    elif state not in LABELS:
        state = 'UNKNOWN'
    if state == 'COMPLETE' and (result.get('completion') is False or result.get('state') in {
            'PARTIAL', 'FAILED', 'WAITING', 'WAITING_DATA', 'ERROR'}):
        state = 'UNKNOWN'
    detail = '已完成，复验复用' if state == 'COMPLETE' and reason in REUSED else ''
    if reason and state != 'COMPLETE':
        detail = ('本轮有未完成项，详细回执见运行记录' if reason == 'PHASE_DETAILS_TRUNCATED'
                  else '阶段原因：' + reason)
    if row.get('phase') == 'data' and (result.get('issue_counts') or result.get('request_counts') or 'requests_this_run' in result):
        notes = [f"阶段请求计数 {result['requests_this_run']} 次"] if 'requests_this_run' in result else []
        names = {'SOURCE_COOLDOWN': '来源冷却', 'NETWORK_ERROR': '网络失败', 'REQUEST_COOLDOWN': '请求冷却'}
        if result.get('request_counts'):
            notes.extend(label + ' ' + str(result['request_counts'].get(k, '待核'))
                         for k, label in [('dispatched', '实际发出'), ('succeeded', '成功'),
                                          ('failed', '发出后失败'), ('budget_paused', '额度未发')])
        elif notes:
            notes.append('成功／已发失败／额度未发分项待核')
        notes.extend(f'{names.get(k, k)} {v} 项' for k, v in (result.get('issue_counts') or {}).items())
        detail = ' · '.join(filter(None, [detail, *notes]))
    return _view(state, detail, started_at=row['started_at'], finished_at=row['finished_at'],
                 next_retry_at=result.get('next_retry_at'), reason=reason)


def _input_review_view(tasks, phases, account, day, target, now):
    identity = account['account_id']
    phase = _latest(phases, 'input_review', day, account=identity,
                    exact_account=account.get('strategy_id') == 'S4')
    # Individual phase entries rotate out of the live journal. Its latest task
    # receipt for this account and business date stays in the same projection.
    key = f'statement-inputs:{day}:{identity}'
    task = tasks.get(key) or {}
    if not isinstance(task, dict):
        return _view('UNKNOWN', '分户复查回执无法确认')
    stamp = _instant(task.get('recorded_at'))
    if phase and (not stamp or _instant(phase['recorded_at']) >= stamp):
        view = _phase_view(phase, now)
        if view['state'] == 'COMPLETE' and phase['result'].get('changed') is False:
            view['detail'] = '已复查，无新增账务变化'
        return view
    if task:
        result = task.get('result') or {}
        if (task.get('key') != key or not stamp or stamp.date().isoformat() < day
                or stamp > now or not isinstance(result, dict)):
            return _view('UNKNOWN', '分户复查回执无法确认')
        if task.get('state') == 'COMPLETE':
            if result.get('session') != day or result.get('state') not in {'APPLIED', 'ALREADY_APPLIED'}:
                return _view('UNKNOWN', '分户复查回执与业务日或结果不符')
            detail = '复用分户复查回执'
            if result.get('changed') is False:
                detail += '，无新增账务变化'
            return _view('COMPLETE', detail, finished_at=stamp.isoformat(), reason='REVIEW_RECEIPT_REUSED')
        return _phase_view({'state': task.get('state'), 'result': _result(result),
                            'started_at': None, 'finished_at': stamp.isoformat()}, now)
    # A terminal account can skip the explicit review altogether. The finance
    # receipt is issued only after the workflow has also confirmed no due work.
    key = f'archive-finance:{day}:{target}'
    finance = tasks.get(key) or {}
    rows = finance.get('result') if isinstance(finance, dict) else None
    row = rows.get(identity) if isinstance(rows, dict) else None
    if isinstance(row, dict) and finance.get('key') == key and finance.get('state') == 'COMPLETE':
        confirmed = _instant(row.get('confirmed_at'))
        recorded = _instant(finance.get('recorded_at'))
        entry = _session(account, target)
        plan = entry.get('plan') or {}
        matches = (row.get('state') == 'FROZEN' and row.get('plan_id')
                   and row['plan_id'] == plan.get('plan_id') and plan.get('status') in {'FROZEN', 'EMPTY'}
                   or row.get('state') == 'MISSED_CUTOFF' and entry.get('no_plan_reason') == 'MISSED_CUTOFF'
                   and account.get('strategy_id') == 'S4' and not plan and row.get('plan_id') is None)
        if (matches and confirmed and recorded and confirmed <= recorded <= now
                and day <= confirmed.date().isoformat() and not account.get('restate_from')
                and day <= (account.get('settled_through') or '') and day <= (account.get('valued_through') or '')):
            return _view('COMPLETE', '复用分户核验回执，已确认无新增账务待办',
                         finished_at=confirmed.isoformat(), reason='REVIEW_RECEIPT_REUSED')
    return _phase_view(None, now, fallback='WAITING_UPSTREAM')


def _combine(rows, *, unit='户'):
    if not rows:
        return _view('NOT_REQUIRED', '没有已登记账户')
    priority = ('FAILED', 'INTERRUPTED', 'UNKNOWN', 'MISSED', 'RUNNING', 'COOLDOWN',
                'WAITING_DATA', 'WAITING_UPSTREAM', 'PENDING', 'SCHEDULED', 'DISABLED')
    counts = {}
    for row in rows:
        key = row['state']
        counts[key] = counts.get(key, 0) + 1
    state = next((key for key in priority if key in counts), 'COMPLETE' if 'COMPLETE' in counts else 'NOT_REQUIRED')
    detail = '；'.join(f'{LABELS.get(key, key)} {count} {unit}' for key, count in counts.items())
    starts = [row['started_at'] for row in rows if row.get('started_at')]
    finishes = [row['finished_at'] for row in rows if row.get('finished_at')]
    return _view(state, detail, started_at=min(starts) if starts else None,
                 finished_at=max(finishes) if finishes and all(row['state'] in {
                     'COMPLETE', 'NOT_REQUIRED'} for row in rows) else None)


def _account_gate(account, day):
    if account.get('state') != 'READY':
        return _view('UNKNOWN', '该账户的账本摘要无法确认')
    start = _day(account.get('simulation_start_session'))
    if not start:
        return _view('DISABLED', '账户尚未激活观察')
    if not day:
        return _view('UNKNOWN', '交易日期未知')
    if start > day:
        return _view('NOT_REQUIRED', '尚未到该账户观察起点')
    return None


def _session(account, day):
    value = account.get('sessions', {}).get(day, {})
    return value if isinstance(value, dict) else {}


def _plan(account, day, previous, rows, now, settings):
    gate = _account_gate(account, day)
    if gate:
        return gate
    phase = _latest(rows, 'plan', previous, target=day, account=account['account_id'])
    persisted = _session(account, day).get('plan')
    if persisted and _session(account, day).get('no_plan_reason') == 'MISSED_CUTOFF':
        return _view('UNKNOWN', '同日冻结计划与最终缺单登记冲突', reason='FROZEN_AND_MISSED_CONFLICT')
    if persisted and persisted.get('status') in {'FROZEN', 'EMPTY'}:
        frozen = _instant(persisted.get('confirmed_at', persisted.get('frozen_at')))
        if persisted.get('target_session') != day or not frozen or frozen > now or frozen >= _at(day, '09:00'):
            return _view('UNKNOWN', '冻结记录的时点无法确认')
        if phase and phase['source_state'] != 'RUNNING' and _phase_view(phase, now)['state'] in {
                'FAILED', 'UNKNOWN'} and (_instant(phase.get('recorded_at')) or frozen) >= frozen:
            return _view('UNKNOWN', '已有冻结计划，但本轮核查结果存在差异')
        return _view('COMPLETE', '已保存合法空计划' if persisted['status'] == 'EMPTY' else '原计划已冻结',
                     finished_at=frozen.isoformat(), order_count=persisted.get('order_count'))
    key = STRATEGIES.get(account.get('strategy_id'))
    if not key or not settings.raw['strategies'].get(key, {}).get('enabled'):
        return _view('DISABLED', '该账户策略未启用')
    if now >= _at(day, '09:00'):
        cause = _reason(_session(account, day).get('no_plan_reason'))
        if cause == 'MISSED_CUTOFF':
            return _view('MISSED', '已登记09:00截止缺单，不补造历史交易', reason=cause)
        return _view('MISSED', '已过09:00，未见冻结；截止登记待核' + (f'；较早记录 {cause}' if cause else ''),
                     reason='CUTOFF_RECEIPT_PENDING')
    model = _session(account, day).get('model_planning')
    if model:
        from china_stock_sim.common.model_status import model_label

        message = model_label(model)
        if message:
            current = {'MODEL_FAILED': 'FAILED', 'MODEL_EVIDENCE_UNKNOWN': 'UNKNOWN'}.get(model['state'], 'PENDING')
            return _view(current, message, reason=model['state'])
    if (_session(account, day).get('no_plan_reason') == 'MODEL_FAILED'
            or phase and phase['result'].get('state') == 'MODEL_FAILED'):
        return _view('FAILED', '模型规划失败，目标计划尚未冻结', reason='MODEL_FAILED')
    if phase:
        value = _phase_view(phase, now)
        return _view('UNKNOWN', '阶段报告完成，但未找到冻结记录') if value['state'] == 'COMPLETE' else value
    if previous and account.get('simulation_start_session') != day and (
            not account.get('settled_through') or account['settled_through'] < previous
            or not account.get('valued_through') or account['valued_through'] < previous):
        return _view('WAITING_UPSTREAM', '等待前一交易日账务和估值完成')
    return _view('PENDING', '等待在09:00前完成规划')


def _settlement(account, day, rows, now, *, exact_account=False):
    phase = _latest(rows, 'settlement', day, account=account['account_id'], exact_account=exact_account)
    statement = _session(account, day).get('statement')
    if statement:
        if statement.get('requires_restatement') or account.get('restate_from') and day >= account['restate_from']:
            return _view('WAITING_DATA', '已发布账单待重述，历史原账单保留')
        if statement.get('accounting_status') == 'COMPLETE' and statement.get('valuation_status') == 'FINAL':
            close = _latest(rows, 'close', day, account=account['account_id'], exact_account=True)
            if (close and _phase_view(close, now)['state'] in {'FAILED', 'UNKNOWN', 'WAITING_DATA'}
                    and _instant(close.get('recorded_at')) and _instant(statement.get('processed_at'))
                    and _instant(close['recorded_at']) >= _instant(statement['processed_at'])):
                return _view('UNKNOWN', '已有最终账单，本轮关账仍有待核事项', reason=close['result'].get('reason'))
            processed = _instant(statement.get('processed_at'))
            if not processed or processed > now:
                return _view('UNKNOWN', '日结记录时点无法确认')
            if _session(account, day).get('pending_order_count', 0):
                return _view('UNKNOWN', '日结与未决订单记录存在差异')
            if phase and phase['source_state'] != 'RUNNING' and _phase_view(phase, now)['state'] in {
                    'FAILED', 'UNKNOWN'}:
                return _view('UNKNOWN', '已发布日结，但本轮核查结果存在差异')
            if not account.get('settled_through') or account['settled_through'] < day or not account.get(
                    'valued_through') or account['valued_through'] < day:
                return _view('WAITING_UPSTREAM', '该日账单已保存，前序连续账务仍待完成')
            return _view('COMPLETE', '账务完成且估值FINAL', finished_at=_iso(statement.get('processed_at')))
        return _view('WAITING_DATA', '账务或估值尚未全部完成')
    value = _phase_view(phase, now, fallback='WAITING_UPSTREAM')
    return _view('UNKNOWN', '阶段报告完成，但未找到该日日结') if value['state'] == 'COMPLETE' else value


def _settlement_phases(identity, day, phases, now, value, gate, *, exact_account=False):
    # A final statement can outlive the individual phase records. It proves
    # settlement, but cannot say which optional substeps ran or were skipped.
    fallback = 'UNKNOWN' if value['state'] == 'COMPLETE' else 'WAITING_UPSTREAM'
    children = [{'id': phase, 'title': TITLES[phase], **(gate or _phase_view(
        _latest(phases, phase, day, account=identity, exact_account=exact_account), now,
        fallback=fallback))} for phase in ('entitlements_before', 'execution', 'entitlements_after', 'close')]
    if value['state'] == 'COMPLETE':
        for child in children[:-1]:
            if child['state'] == 'UNKNOWN' and child.get('detail') == '尚无本业务日可确认的阶段记录':
                child['label'] = '近期日志无独立回执'
        children[-1].update(_view('COMPLETE', '由已保存日结确认', finished_at=value['finished_at']))
    return children


def _scheduler_public(value):
    value = value if isinstance(value, dict) else {}
    result = {key: value.get(key) if type(value.get(key)) is bool else None
              for key in ('enabled', 'installed', 'loaded', 'file_matches', 'supported')}
    result.update(state=_reason(value.get('state')) or 'UNKNOWN',
                  query_error=_reason(value.get('query_error')),
                  label=_text(value.get('label'), 96))
    runtime = value.get('runtime') if isinstance(value.get('runtime'), dict) else {}
    result['runtime'] = {'state': runtime.get('state') if runtime.get('state') in {
        'RUNNING', 'IDLE', 'UNKNOWN'} else 'UNKNOWN',
        'pid': runtime.get('pid') if type(runtime.get('pid')) is int and runtime['pid'] > 0 else None,
        'last_exit_code': runtime.get('last_exit_code') if type(runtime.get('last_exit_code')) is int else None}
    return result


def _schedulers(settings, supplied):
    uploader = None
    if supplied is None:
        try:
            from .launchd import status
            workflow = status(settings)
        except Exception:
            workflow = {'state': 'UNKNOWN'}
        try:
            from .dashboard_launchd import status as monitor_status
            monitor = monitor_status(settings)
        except Exception:
            monitor = {'state': 'UNKNOWN'}
        try:
            from china_stock_sim.publishing.launchd import status as upload_status
            uploader = upload_status(settings.root)
        except ModuleNotFoundError as exc:
            if exc.name != 'china_stock_sim.publishing':
                uploader = {'state': 'UNKNOWN'}
        except Exception:
            uploader = {'state': 'UNKNOWN'}
    elif 'workflow' in supplied or 'monitor' in supplied or 'uploader' in supplied:
        uploader = supplied.get('uploader')
        workflow, monitor = supplied.get('workflow', {}), supplied.get('monitor', {})
    else:
        workflow, monitor = supplied, {}
    result = {'workflow': _scheduler_public(workflow), 'monitor': _scheduler_public(monitor)}
    if uploader is not None:
        result['uploader'] = _scheduler_public(uploader)
    return result


def _maintenance(settings):
    path = settings.root / 'data/state/dashboard-maintenance.json'
    if not path.exists():
        return {'state': 'INACTIVE', 'active': False}
    try:
        if path.is_symlink() or path.stat().st_size > 16_384:
            raise ValueError('不可读取维护状态')
        value = json.loads(path.read_text())
        if type(value.get('active')) is not bool:
            raise ValueError('维护状态无效')
        return {'state': 'ACTIVE' if value['active'] else 'INACTIVE', 'active': value['active']}
    except (OSError, ValueError, TypeError, AttributeError):
        return {'state': 'UNKNOWN', 'active': None}


def _publication(settings, now):
    try:
        from china_stock_sim.publishing.state import read_publication_status, safe_trading_revisions
    except ModuleNotFoundError as exc:
        if exc.name == 'china_stock_sim.publishing':
            return {'state': 'NOT_CONFIGURED', 'configured': False, 'enabled': False,
                    'reason': 'LOCAL_COMPONENT_NOT_INSTALLED'}
        return {'state': 'UNKNOWN', 'reason': 'LOCAL_COMPONENT_IMPORT_FAILED'}
    except ImportError:
        return {'state': 'UNKNOWN', 'reason': 'LOCAL_COMPONENT_IMPORT_FAILED'}
    try:
        value = read_publication_status(settings.root, now=now)
        public = {key: _text(value[key]) if isinstance(value[key], str) else value[key]
                for key in ('state', 'configured', 'enabled', 'last_success_at', 'last_success_slot',
                            'next_due_at', 'next_regular_at', 'outstanding_slot', 'last_failure_at', 'confirmed_at', 'failure_slot',
                            'next_retry_at', 'source_sampled_at', 'published_at', 'mode', 'reason',
                            'last_error', 'scheduled_for', 'schedule', 'deployment')
                if key in value and isinstance(value[key], (str, bool, int, type(None)))}
        if value.get('failure_tool'):
            from china_stock_sim.publishing.state import safe_tool_failure
            public['failure_tool'] = safe_tool_failure(value['failure_tool'])
        if 'trading_revisions' in value:
            public['trading_revisions'] = safe_trading_revisions(value['trading_revisions'])
        return public
    except Exception:
        return {'state': 'UNKNOWN'}


def _strategy_four_account_gate(account, day):
    if account is None:
        return _view('WAITING_DATA', '等待已登记的策略四账户')
    if account.get('strategy_id') != 'S4':
        return _view('UNKNOWN', '指定账户的策略身份与S4不符')
    return _account_gate(account, day)


def _strategy_four_identity(identity, account, day):
    name = _session(account, day).get('display_name') if account else None
    return {'account_id': _text(identity, 128), 'display_name': _text(name or identity, 80)}


def _strategy_four_view(identity, account, phases, day, target, now, *, node_gate=None, saved=None):
    messages = {
        'COMPLETE_WITH_S4_MISSED_CUTOFF': '本轮完成，S4 截止缺单',
        'S4_PRIMARY_WORK_PENDING': '等待原三户关键流程完成',
        'S4_ROUND_BUDGET_EXHAUSTED': '本轮剩余额度不足',
        'S4_DECISION_RESERVE_EXHAUSTED': '本轮已到规划核验预留边界',
        'S4_SETTLEMENT_PENDING': '等待本户历史撮合、日结或估值',
        'S4_INPUT_REVIEW_PENDING': '等待本户输入复查',
        'DISCOVERY_COVERAGE_PENDING': '公告目录缺证，暂缓新增买入',
        'TARGET_BUDGET_EXHAUSTED': '本目标日公告采集额度已用完',
    }
    base = {**_strategy_four_identity(identity, account, target), 'session': day, 'target_session': target}
    gate = _strategy_four_account_gate(account, target) or node_gate
    if gate:
        return {**base, **gate}
    phases = [row for row in phases if _instant(row['recorded_at']) <= now]
    phase = _latest(phases, 'strategy_four', day, target=target, account=identity, exact_account=True)
    values = phase['result'] if phase else {}
    history = []
    for row in phases:
        if (row['phase'] != 'strategy_four' or row['account_id'] != identity
                or row['session'] != day or row['target_session'] != target
                or row['source_state'] == 'RUNNING' or _instant(row['recorded_at']) > now):
            continue
        raw = row['result']
        reason = raw.get('collection_reason') or raw.get('reason') or raw.get('state')
        mark = [reason, raw.get('directories_complete'), raw.get('directories_required')]
        if history and history[-1]['mark'] == mark:
            history[-1].update(last_at=row['recorded_at'], rounds=history[-1]['rounds'] + 1)
        else:
            history.append({'mark': mark, 'first_at': row['recorded_at'], 'last_at': row['recorded_at'], 'rounds': 1})
    persisted = _session(account, target).get('plan')
    frozen = _instant(persisted.get('confirmed_at', persisted.get('frozen_at'))) if persisted else None
    if persisted and _session(account, target).get('no_plan_reason') == 'MISSED_CUTOFF':
        result = _view('UNKNOWN', '同日冻结计划与最终缺单登记冲突', reason='FROZEN_AND_MISSED_CONFLICT')
    elif (frozen and target and frozen <= now and frozen < _at(target, '09:00')
            and persisted.get('target_session') == target and persisted.get('status') in {'FROZEN', 'EMPTY'}
            and values.get('state') not in {'FAILED', 'INTEGRITY_ERROR'}):
        result = _view('COMPLETE', '已冻结合法空计划' if persisted['status'] == 'EMPTY' else '原计划已冻结',
                       finished_at=frozen.isoformat(), order_count=persisted.get('order_count'))
    elif target and now >= _at(target, '09:00') and not persisted:
        cause = _reason(_session(account, target).get('no_plan_reason'))
        result = (_view('MISSED', '已登记截止缺单', reason=cause) if cause == 'MISSED_CUTOFF' else
                  _view('MISSED', '目标日未见冻结，截止登记待核', reason='CUTOFF_RECEIPT_PENDING'))
    else:
        result = _phase_view(phase, now, fallback='WAITING_UPSTREAM')
        message = messages.get(values.get('collection_reason')) or messages.get(values.get('reason'))
        if message and result['state'] not in {'FAILED', 'INTERRUPTED', 'COMPLETE'}:
            result = _view('WAITING_UPSTREAM' if values.get('state') == 'SKIPPED' else 'WAITING_DATA',
                           message, started_at=result.get('started_at'), finished_at=result.get('finished_at'))
        elif result['state'] == 'COMPLETE':
            result = _view('UNKNOWN', '阶段报告完成，但未找到可确认的冻结记录')
    keys = ['elapsed_ms', 'requests_this_run', 'directories_complete', 'directories_required',
            'collection_reason', 'prewarm_state', 'failure_code']
    if result['state'] in {'WAITING_DATA', 'WAITING_UPSTREAM', 'COOLDOWN', 'MISSED'}:
        prior = next((r['result'] for r in reversed(phases) if r['phase'] == 'strategy_four'
                      and r['account_id'] == identity and r['session'] == day and r['target_session'] == target
                      and _instant(r['recorded_at']) <= now and 'missing_windows' in r['result']), {})
        values = {**(saved or {}), **prior, **values}
        keys.extend(('blocker', 'remaining_directory_requests', 'remaining_seconds', 'remaining_market_requests',
                     'remaining_pdf_requests', 'remaining_pdf_bytes', 'candidate_count', 'document_count',
                     'source_status', 'source_cooldowns', 'pages', 'last_progress_at', 'next_retry_at'))
        keys.extend(('collection_state', 'remaining_batches', 'missing_windows',
                      'missing_documents', 'wake_condition', 'required_evidence'))
    metrics = {key: values[key] for key in keys if key in values}
    if result['state'] == 'COMPLETE' and frozen:
        metrics.pop('elapsed_ms', None)
        for row in phases:
            if (row['phase'] == 'plan' and row['account_id'] == identity and row['session'] == day
                    and row['target_session'] == target and row['result'].get('state') == 'FROZEN'):
                first, last = _instant(row['started_at']), _instant(row['finished_at'])
                if first and last and first <= frozen <= last:
                    metrics['elapsed_ms'] = row['result'].get('elapsed_ms', round((last - first).total_seconds() * 1000))
                    break
    if saved and saved.get('latest_collection_gaps') and result['state'] in {'MISSED', 'WAITING_DATA'}:
        metrics['latest_collection_gaps'] = saved['latest_collection_gaps']
    return {**base, **result, **metrics, 'history': history[-32:]}


def _indicator_observation(event, day, target, now, primary_accounts, fourth_account):
    if (not isinstance(event, dict) or event.get('schema_version') != 1 or event.get('financial_write') is not False
            or event.get('test_instance') is not False
            or event.get('business_session') != day or event.get('target_session') != target):
        return None
    observed = _instant(event.get('observed_at'))
    state = event.get('display_state')
    if not observed or observed > now or state not in ('READY', 'WORKING', 'WAITING', 'BLOCKED', 'UNKNOWN'):
        return None
    expires = _instant(event.get('expires_at'))
    if state == 'READY':
        sampled = _instant(event.get('sampled_at'))
        fourth = event.get('strategy_four')
        accounts = event.get('accounts')
        if (not isinstance(accounts, list) or len(accounts) != len(primary_accounts)
                or any(not isinstance(a, dict) or not isinstance(a.get('account_id'), str)
                       or a.get('ready') is not True for a in accounts)
                or {a['account_id'] for a in accounts} != primary_accounts
                or (fourth_account is not None and (event.get('primary_state') != 'READY' or not isinstance(fourth, dict)
                    or fourth.get('account_id') != fourth_account or fourth.get('ready') is not True))
                or (fourth_account is None and (fourth is not None or event.get('primary_state') is not None))
                or not sampled or sampled > now or (sampled - observed).total_seconds() >= 1
                or not (_at(day, '18:10') <= sampled < _at(target, '09:00'))
                or not expires or max(observed, sampled) >= expires or (expires - sampled).total_seconds() > 90.01):
            return None
    if state == 'UNKNOWN' and event.get('label') == '待晚间':
        state = 'DAYTIME'
    reviews = {}
    if not event.get('issue') and expires and now < expires and _instant(event.get('sampled_at')):
        for item in [*(event.get('accounts') or []), event.get('strategy_four')]:
            if not isinstance(item, dict) or item.get('account_id') not in {*primary_accounts, fourth_account}:
                continue
            reviewed, water = _instant(item.get('reviewed_at')), _instant(item.get('market_watermark'))
            if (reviewed and water and max(reviewed, water) <= _instant(event['sampled_at'])
                    and item.get('scope') in {'GLOBAL_ALL', 'GLOBAL_EXCLUDING_S4_DISCLOSURES'}):
                reviews[item['account_id']] = {'reviewed_at': reviewed.isoformat(), 'watermark': water.isoformat(),
                    'account_revision': item.get('account_revision'), 'report_revision': item.get('report_revision'),
                    'covered': reviewed >= water}
    from china_stock_sim.readiness.domain import MESSAGES
    codes = [event.get('issue')]
    if isinstance(event.get('reason_codes'), list):
        codes.extend(event['reason_codes'])
    for account in [*(event.get('accounts') or []), event.get('strategy_four')]:
        if isinstance(account, dict) and isinstance(account.get('reason_codes'), list):
            codes.extend(account['reason_codes'])
    allowed = {*MESSAGES, 'EXPIRED', 'WAKE_RECHECK', 'CLOCK_OR_RESUME_RECHECK'}
    diagnostics = list(dict.fromkeys(code for code in codes if isinstance(code, str) and code in allowed))
    return {'state': state, 'reviews': reviews, 'observed_at': observed.isoformat(), 'sampled_at': _iso(event.get('sampled_at')),
            'expires_at': _iso(event.get('expires_at')), 'session': day, 'target_session': target,
            'fresh': bool(expires and now < expires), **({'reason_codes': diagnostics[:16]} if diagnostics else {}),
            **({'generation': event['delivery_generation']} if state == 'READY' and re.fullmatch(
                r'[0-9a-f]{64}', str(event.get('delivery_generation'))) else {})}


def capture_native_sample(root):
    """Pin the small native receipt before collecting slower live financial facts."""
    from china_stock_sim.ledger.backup_links import owned_regular

    try:
        path = owned_regular(root, 'logs/shutdown-indicator/latest.json')
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None
            raw = stream.read(256 * 1024 + 1)
        if len(raw) <= 256 * 1024:
            event = json.loads(raw)
            if isinstance(event, dict):
                return event
    except (OSError, ValueError, RecursionError):
        pass
    return None


def _native_owner_issue(root, event):
    """Match the official launchd job and the Swift process instance, without revalidating its build."""
    from china_stock_sim.desktop.indicator import render

    from .launchd import _command, runtime_fields

    try:
        job = render(root)
        reply = _command(['print', f'gui/{os.getuid()}/' + job['label']], subprocess.run)
    except subprocess.TimeoutExpired:
        return 'NATIVE_OWNER_QUERY_TIMEOUT'
    except (OSError, ValueError, subprocess.SubprocessError):
        return 'NATIVE_OWNER_UNAVAILABLE'
    if reply.returncode in (3, 113):
        return 'NATIVE_PROCESS_NOT_LOADED'
    if reply.returncode:
        return 'NATIVE_OWNER_UNAVAILABLE'
    owner = runtime_fields(reply)
    if owner['state'] != 'RUNNING' or owner['pid'] != event['pid']:
        return 'NATIVE_PROCESS_MISMATCH'
    program = re.search(r'^\s*program = ([^\n]+)$', reply.stdout, re.MULTILINE)
    if not program or program[1].strip() != job['plist']['ProgramArguments'][0]:
        return 'NATIVE_PROGRAM_MISMATCH'
    newest = capture_native_sample(root)
    if newest is None:
        return 'NATIVE_CURRENT_EVENT_UNAVAILABLE'
    if (newest.get('test_instance') is not False or newest.get('financial_write') is not False
            or newest.get('pid') != event['pid'] or newest.get('process_instance') != event['process_instance']):
        return 'NATIVE_PROCESS_MISMATCH'
    return None


def _current_native_sample(settings, event, window, now):
    """A later update by the same signed process cannot replace the as-of-start sample."""
    try:
        if not event:
            return None
        pid, instance = event['pid'], event['process_instance']
        if type(pid) is not int or pid <= 0 or str(UUID(instance)) != instance.lower():
            return None
        sampled, observed, expires = (_instant(event.get(key)) for key in ('sampled_at', 'observed_at', 'expires_at'))
        if (not sampled or not observed or not expires or not sampled <= now < expires or observed > now
                or (sampled - observed).total_seconds() >= 1 or (expires - sampled).total_seconds() > 90.01):
            return None
        fourth = options(settings)
        day, target = window['business_session'], window['target_session']
        view = _indicator_observation(event, day, target, now, {a.id for a in settings.accounts}, fourth[0] if fourth else None)
        if (not view or not view['fresh'] or (event.get('issue') and view['state'] != 'UNKNOWN')
                or (view['state'] == 'DAYTIME' and not window['daytime'])):
            return None
        issue = _native_owner_issue(settings.root, event)
        if issue:
            return {**view, 'state': 'UNKNOWN', 'fresh': False, 'reviews': {}, 'reason': issue}
        return view
    except (TypeError, ValueError, OSError, AttributeError, KeyError, subprocess.SubprocessError):
        return None


def _completion_witness(settings, generation, versions, day, target, now, required, fourth):
    path = settings.root / 'logs/shutdown-indicator/witnesses' / (generation + '.json')
    try:
        if any(p.is_symlink() for p in (path, path.parent, path.parent.parent, path.parent.parent.parent)):
            return None
        with path.open('rb') as stream:
            raw = stream.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            return None
        event = json.loads(raw)
        view = _indicator_observation(event, day, target, now, {a.id for a in settings.accounts}, fourth)
        if (not view or view['state'] != 'READY' or event.get('scope_verified') is not True
                or event.get('delivery_generation') != generation or event.get('delivery_versions') != versions
                or not re.fullmatch(r'[0-9A-Fa-f-]{36}', str(event.get('process_instance')))
                or type(event.get('pid')) is not int or event['pid'] <= 0
                or not required <= _instant(view['sampled_at']) <= _instant(view['observed_at']) <= now):
            return None
        return {**view, 'pid': event['pid'], 'process_instance': event['process_instance'],
                'delivery_generation': generation, 'delivery_versions': versions}
    except (ValueError, OSError, TypeError, AttributeError):
        return None


def _indicator_history(settings, day, target, now, fourth_account):
    directory = settings.root / 'logs/shutdown-indicator'
    primary_accounts = {a.id for a in settings.accounts}
    samples = set()
    latest = None
    if directory.is_symlink() or directory.parent.is_symlink():
        return [], None
    for name in ('events.previous.jsonl', 'events.jsonl', 'latest.json'):
        path = directory / name
        try:
            if path.is_symlink() or not path.is_file():
                continue
            with path.open('rb') as stream:
                if path.stat().st_size > 4 * 1024 * 1024:
                    if name == 'latest.json':
                        continue
                    stream.seek(-4 * 1024 * 1024, 2)
                    stream.readline()
                for line in stream:
                    if target.encode() not in line:
                        continue
                    if name != 'latest.json' and b'READY' not in line:
                        continue
                    try:
                        observation = _indicator_observation(json.loads(line), day, target, now,
                                                             primary_accounts, fourth_account)
                    except (ValueError, UnicodeError):
                        continue
                    if observation and observation['state'] == 'READY':
                        samples.add(_instant(observation['observed_at']))
                    if name == 'latest.json':
                        latest = observation
        except OSError:
            continue
    return sorted(samples), latest


def _capture_observation(root, identity, cap, expectation, rules, now):
    from china_stock_sim.ledger.backup_links import owned_regular
    seal = _instant(cap.get('sealed_at') or cap.get('seal_confirmed_at'))
    previous = _instant(cap.get('verified_at'))
    receipt = cap.get('verification_receipt') or {}
    checked = _instant(receipt.get('checked_at'))
    historical = previous.isoformat() if previous and previous <= now else None
    outcome = {'seal_confirmed': False, 'verification_state': 'UNSEALED',
               'current_verified_at': None, 'historical_verified_at': historical}
    if not seal or seal > now or not re.fullmatch(r'daily-workflow-[0-9a-f]{64}', identity):
        return outcome
    try:
        path = owned_regular(root, f'data/backups/ledger/{identity}/manifest.json')
        info = path.stat()
        marker = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        prior_digest = receipt.get('manifest_sha256') if receipt.get('state') == 'READY' and receipt.get('backup_id') == identity else None
        manifest_id, checksum = _seal_digest(path, marker, prior_digest)
        current = path.stat()
        if (manifest_id != identity or marker !=
                (current.st_dev,current.st_ino,current.st_size,current.st_mtime_ns,current.st_ctime_ns)):
            return {**outcome, 'verification_state': 'SEAL_UNCONFIRMED'}
    except (OSError, ValueError, KeyError, TypeError):
        return {**outcome, 'verification_state': 'SEAL_UNCONFIRMED'}
    outcome.update(seal_confirmed=True,verification_state='PENDING')
    if not receipt or receipt.get('state') != 'READY':
        return outcome
    if (not historical or not checked or not seal <= checked <= now or receipt.get('backup_id') != identity
            or receipt.get('manifest_sha256') != checksum or not isinstance(expectation, dict)
            or not isinstance(expectation.get('versions'), list) or not expectation['versions']
            or expectation['versions'] != cap.get('versions')):
        return {**outcome, 'verification_state': 'RECEIPT_UNCONFIRMED'}
    if not rules or receipt.get('verification_rules_digest') != rules:
        return {**outcome, 'verification_state': 'RULES_CHANGED' if rules and receipt.get('verification_rules_digest') else 'RULES_UNCONFIRMED'}
    return {**outcome, 'verification_state':'CURRENT', 'current_verified_at':checked.isoformat()}


@lru_cache(maxsize=256)
def _seal_digest(path, marker, attested):
    import hashlib
    import stat
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError('seal is not a regular file')
    with path.open('rb') as stream:
        checksum = hashlib.file_digest(stream, 'sha256').hexdigest()
        if attested:
            if attested != checksum:
                raise ValueError('sealed manifest digest changed')
            # The positive receipt authenticates these exact bytes. Read the
            # canonical writer's outer identifier and final status without
            # expanding thousands of fully authenticated original-file entries.
            stream.seek(0)
            first = stream.read(1024)
            stream.seek(max(0, marker[2] - 1024))
            last = stream.read(1024)
            identity = re.match(rb'\s*\{\s*"backup_id"\s*:\s*"(daily-workflow-[0-9a-f]{64})"\s*,', first)
            if identity and re.search(rb'"state"\s*:\s*"COMPLETE"\s*\}\s*$', last):
                return identity.group(1).decode('ascii'), checksum
        # An unverified or differently ordered historical manifest needs its
        # own structural read before making even a seal-only statement.
        stream.seek(0)
        manifest = json.load(stream)
    if not isinstance(manifest, dict) or manifest.get('state') != 'COMPLETE':
        raise ValueError('seal has no completed manifest')
    return manifest.get('backup_id'), checksum


def _evening(settings, raw, phases, accounts, day, target, now, optional):
    if not day or not target or not optional or not accounts:
        return {}
    saved = raw.get('evenings', {}).get(target, {})
    # Records predating due_at were timed against the former 19:00 gate.
    if saved.get('started_at'):
        due = _instant(saved.get('due_at')) or _at(day, '19:00')
    else:
        due = evening_due_at(day, settings.raw['schedule'])
    cutoff = _at(target, settings.raw['schedule']['plan_cutoff'])
    starts = [_instant(r.get('started_at')) for r in raw.get('runs', {}).values()
              if r.get('attempts') and r['attempts'][-1].get('metadata', {}).get('target_session') == target]
    start = _instant(saved.get('started_at')) or min((t for t in starts if t and due <= t < cutoff), default=None)
    rows, frozen = [], []
    for a in accounts:
        identity = a['account_id']
        plan = optional if identity == optional.get('account_id') else _plan(a, target, day, phases, now, settings)
        entry = _session(a, target)
        fact = entry.get('plan') or {}
        stamp = _instant(fact.get('confirmed_at', fact.get('frozen_at')))
        valid = (fact.get('status') in {'EMPTY', 'FROZEN'} and fact.get('target_session') == target
                 and entry.get('no_plan_reason') != 'MISSED_CUTOFF' and stamp and stamp < cutoff and stamp <= now)
        if valid:
            frozen.append(stamp)
        settlement = _session(a, day).get('statement') or {}
        phase = _latest(phases, 'plan', day, target=target, account=identity, exact_account=True)
        progress_at = stamp if valid else _instant(plan.get('last_progress_at'))
        if not progress_at and settlement.get('processed_at'):
            progress_at = _instant(settlement['processed_at'])
        wait_since = None
        if identity == optional.get('account_id') and optional.get('history'):
            wait_since = _instant(optional['history'][-1]['first_at'])
        missed_at = _instant(entry.get('no_plan_at')) if entry.get('no_plan_reason') == 'MISSED_CUTOFF' else None
        rows.append({'account_id': identity, 'detail': plan.get('detail'), 'state': plan.get('state'),
                     'reason': plan.get('reason'), 'plan_recorded_at': fact.get('frozen_at') if valid else None,
                     'input_state': _input_review_view(
                         raw.get('tasks', {}), phases, a, day, target, now)['state'],
                     'assessment_state': 'COMPLETE' if valid else plan.get('state', 'PENDING'),
                     'last_progress_at': progress_at.isoformat() if progress_at else None,
                     'same_wait_minutes': int((min(now, cutoff)-wait_since).total_seconds()//60)
                     if not valid and wait_since and wait_since <= min(now, cutoff) else None,
                     'settlement_due': bool(a.get('simulation_start_session') and a['simulation_start_session'] <= day),
                     'settled': settlement.get('valuation_status') == 'FINAL' and settlement.get('accounting_status') == 'COMPLETE',
                     'account_revision': a.get('account_revision'),
                     'frozen_at': stamp.isoformat() if valid else None,
                     'order_count': fact.get('order_count') if valid else None,
                     'missed_at': missed_at.isoformat() if missed_at and missed_at <= now else None, 'report_revision': a.get('report_revision'),
                     'rendered_revision': a.get('last_rendered_revision')})
    if start and frozen and min(frozen) < start:
        start = None
    finish = max(frozen) if len(frozen) == len(rows) and len(rows) == len(settings.accounts) + 1 else None
    progress = list(frozen)
    last_optional = _instant(optional.get('last_progress_at'))
    if last_optional and last_optional <= min(cutoff, now):
        progress.append(last_optional)
    peaks = {}
    for event in optional.get('history', []):
        _, done, required = event['mark']
        stamp = _instant(event.get('first_at'))
        if stamp and stamp <= min(cutoff, now) and type(done) is int and done > peaks.get(required, 0):
            progress.append(stamp)
            peaks[required] = done
    last = max(progress, default=None)
    samples, indicator = _indicator_history(settings, day, target, now, optional.get('account_id'))
    for row in rows:
        proof = (indicator or {}).get('reviews', {}).get(row['account_id'], {})
        row['input_coverage'] = (proof if proof and all(type(row.get(k)) is int and row[k] == proof.get(k)
                                for k in ('account_revision', 'report_revision')) else {})
    intervals = []
    timed = dict.fromkeys(('local', 'source', 'model', 'sleep'), 0.0)
    cooldowns = []
    end = finish or min(cutoff, now)
    if start and end >= start:
        for run in raw.get('runs', {}).values():
            for attempt in run.get('attempts', []):
                if attempt.get('metadata', {}).get('target_session') != target:
                    continue
                first = _instant(attempt.get('started_at'))
                stop = _instant(attempt.get('finished_at'))
                if not stop and attempt.get('state') == 'RUNNING':
                    observed = [_instant(p.get('recorded_at')) for p in attempt.get('phases', [])]
                    stop = max((t for t in observed if t and t <= now), default=None)
                if first and stop and max(start, first) < min(end, stop):
                    intervals.append((max(start, first), min(end, stop)))
                    measured = (attempt.get('result') or {}).get('timing_ms', {})
                    if first >= start and stop <= end and all(
                            type(measured.get(k)) in (int, float) and measured[k] >= 0 for k in timed):
                        for k in timed:
                            timed[k] += measured[k] / 1000
                    for phase in attempt.get('phases', []):
                        data = phase.get('result') or {}
                        retry = _instant(data.get('next_retry_at'))
                        if ('COOLDOWN' in str(data.get('reason')) or 'COOLDOWN' in str(data.get('collection_reason'))) and retry and stop < min(retry, end):
                            cooldowns.append((stop, min(retry, end)))
    covered, until = 0, start
    for left, right in sorted(intervals):
        if right > until:
            covered += (right-max(left, until)).total_seconds()
            until = right
    bounds = sorted({p for interval in intervals + cooldowns for p in interval})
    cooling = sum((b-a).total_seconds() for a,b in zip(bounds, bounds[1:])
                  if any(left <= a < right for left,right in cooldowns)
                  and not any(left <= a < right for left,right in intervals))
    history = {}
    history_unavailable = False
    try:
        path = settings.root / 'reports/dashboard-snapshots/evening-outcomes.json'
        history = read_outcomes(path)
    except (OSError, ValueError, RecursionError):
        history_unavailable = True
    prior = history.get(target, {})
    latest_misses = sum(r['missed_at'] is not None for r in rows)
    counted = finish is not None or latest_misses > 0
    prior_days = sorted(day for day in history if day < target)
    history = {day: history[day] for day in prior_days[-(MAX_TARGETS - int(counted)):]}
    complete = sum(row.get('complete') is True for row in history.values())
    misses = sum(row.get('misses', 0) for row in history.values() if type(row.get('misses')) is int)
    samples_minutes = sorted([r['minutes'] for r in history.values() if r.get('complete') is True
                              and type(r.get('minutes')) is int])
    if finish and start:
        samples_minutes = sorted([*samples_minutes, int((finish-start).total_seconds()//60)])
    statistics = {'nights': len(history) + int(counted), 'successful': complete + int(finish is not None),
                  'missed_accounts': misses + latest_misses, 'samples': len(samples_minutes)}
    if history_unavailable:
        statistics['history_unavailable'] = True
    if len(samples_minutes) >= 10:
        from math import ceil
        statistics.update(p50=samples_minutes[ceil(.5*len(samples_minutes))-1],
                          p90=samples_minutes[ceil(.9*len(samples_minutes))-1])
    from china_stock_sim.common import validator_sources
    from china_stock_sim.common.policies import policy_digest
    expected = saved.get('expected_captures') or {}
    registered = saved.get('deliveries') or {}
    try:
        rules = policy_digest(validator_sources.sealed_rules()) if expected or registered else None
    except (OSError, ValueError, TypeError, RuntimeError):
        rules = None
    captures = []
    for key in dict.fromkeys([*registered, *expected]):
        cap = registered.get(key, {})
        captures.append({**cap, 'backup_id': key, 'versions': cap.get('versions') or (expected.get(key) or {}).get('versions', []),
                         **_capture_observation(settings.root, key, cap, expected.get(key), rules, now)})
    milestones = [last] + [_instant(r['missed_at']) for r in rows]
    milestones.extend(_instant(c.get(key)) for c in captures
                      for key in ('captured_at', 'sealed_at', 'seal_confirmed_at', 'verified_at', 'last_progress_at'))
    latest = max((t for t in milestones if t and t <= now), default=None)
    earliest_live = min((t for r in raw.get('runs', {}).values() if (t := _instant(r.get('started_at')))), default=None)
    partial_timing = bool(start and raw.get('run_count', 0) > len(raw.get('runs', {}))
                          and (not earliest_live or earliest_live > start))
    versions = sorted([[a['account_id'], a.get('account_revision'), a.get('report_revision')] for a in accounts])
    for capture in captures:
        capture['current_revision'] = capture.get('versions') == versions
    counts = {'contract': 'CURRENT_ARCHIVE_RECEIPTS', 'verification_rules_digest': rules, 'total': len(captures),
              'unsealed': sum(not c['seal_confirmed'] for c in captures),
              'verified': sum(c['verification_state'] == 'CURRENT' for c in captures),
              'historical_pending': sum(bool(c['historical_verified_at']) and c['verification_state'] != 'CURRENT' for c in captures)}
    delivered = None
    same_cycle = isinstance(prior, dict) and prior.get('session') == day
    first = _instant(prior.get('first_green_at')) if same_cycle else None
    first = min((t for t in (first, *samples) if t and _at(day, '00:00') <= t <= now), default=None)
    from . import delivery_clock

    clock_rows, clock_reports = delivery_clock.candidates(settings.root, prior, day)
    closure, witness = {}, None
    try:
        from china_stock_sim.application.workflow_observation import delivery_evidence
        closure = (delivery_evidence(settings, day, target, now, clock_reports=clock_reports) if clock_reports
                   else delivery_evidence(settings, day, target, now))
    except Exception:
        closure = {'complete': False, 'coverage_complete': False}
    seal_times = [_instant(c.get('sealed_at') or c.get('seal_confirmed_at')) if c['seal_confirmed'] else None for c in captures]
    if (finish and captures and any(c['current_revision'] and _instant(c.get('current_verified_at')) for c in captures)
            and all(seal_times)
            and all(a.get('last_rendered_revision') == a.get('report_revision') for a in accounts)):
        confirmations = [_instant(a.get('report_confirmed_at')) for a in accounts]
        if all(confirmations):
            verified = min(_instant(c['current_verified_at']) for c in captures if c['current_revision'] and _instant(c.get('current_verified_at')))
            ready_after = max(finish, verified, *confirmations, *seal_times)
            generation = closure.get('generation')
            if (closure.get('complete') is True and closure.get('coverage_complete') is True
                    and closure.get('delivery_versions') == versions and _instant(closure.get('ready_after'))
                    and re.fullmatch(r'[0-9a-f]{64}', str(generation))):
                required = max(ready_after, _instant(closure['ready_after']))
                witness = _completion_witness(settings, generation, versions, day, target, now, required, optional.get('account_id'))
                if witness:
                    delivered = _instant(witness['observed_at'])
    necessary_end, guard = None, None
    if closure.get('complete') is True and closure.get('coverage_complete') is True and closure.get('run_receipt'):
        from china_stock_sim.application.workflow_delivery_evidence import necessary_run_end
        try:
            from china_stock_sim.readiness.delivery import available_end_guard
            run = closure['run_receipt']
            before = available_end_guard(settings.root, run) if run.get('invocation') else None
            actual = _instant(necessary_run_end(settings.root, closure['run_receipt'], evidence=closure))
            if actual and actual <= now:
                necessary_end = actual
                if before and before == available_end_guard(settings.root, run):
                    guard = before
        except (ValueError, KeyError, TypeError, OSError):
            pass
    completion_end = max(necessary_end, delivered) if necessary_end and delivered else None
    first_delivery, financial_end = delivery_clock.choose(
        settings, clock_rows, closure, day, target, now, optional.get('account_id'),
        current_row=delivery_clock.compact(witness, closure) if completion_end else None, current_end=completion_end)
    wall = max(0, (financial_end - due).total_seconds()) if financial_end else None
    from china_stock_sim.runtime.net_display import target_timing

    net = target_timing(settings.root, day, target, now, through=financial_end,
                        delivered=financial_end is not None, dashboard=True)
    delivery_minutes = int((delivered-start).total_seconds() // 60) if delivered and start else None
    durations = [r['delivery_minutes'] for r in history.values() if r.get('complete') is True
                 and type(r.get('delivery_minutes')) is int]
    if delivery_minutes is not None:
        durations.append(delivery_minutes)
    if len(durations) >= 10:
        from math import ceil
        durations.sort()
        statistics.update(delivery_samples=len(durations),
                          delivery_p50=durations[ceil(.5*len(durations))-1],
                          delivery_p90=durations[ceil(.9*len(durations))-1])
    last_delivery = None
    if same_cycle:
        for record in (prior.get('first_financial_delivery'), prior.get('historical_delivery'), prior):
            if isinstance(record, dict) and record.get('delivery_generation'):
                stamp = _instant(record.get('delivered_at'))
                if stamp and stamp <= now:
                    last_delivery = stamp
                    break
    return {'target': target, 'session': day, 'due_at': due.isoformat(), 'cutoff': cutoff.isoformat(),
            'deliveries': captures[-64:], 'backup_counts': counts, 'delivery_evidence': closure,
            'necessary_end_at': necessary_end.isoformat() if necessary_end else None, 'necessary_end_guard': guard,
            'native_observation': witness, 'delivery_generation': closure.get('generation') if witness else None,
            'first_green_at': first.isoformat() if first else None,
            'previously_delivered_at': last_delivery.isoformat() if last_delivery else None,
            'indicator': indicator, 'delivery_versions': versions if delivered else None,
            'delivered_at': delivered.isoformat() if delivered else None,
            'delivery_minutes': delivery_minutes, 'completion_end': completion_end.isoformat() if completion_end else None,
            'first_financial_delivery': first_delivery, 'first_financial_end': financial_end.isoformat() if financial_end else None,
            'wall_seconds': wall, 'within_90_minutes': net.get('within_time_budget'), 'net_timing': net,
            'tail_minutes': int((delivered-finish).total_seconds() // 60) if delivered else None,
            'started_at': start.isoformat() if start else None, 'frozen': len(frozen), 'accounts': rows,
            'observed_run_minutes': int(covered // 60) if intervals else None,
            'partial_timing': partial_timing, 'statistics': statistics,
            'latest_milestone_at': latest.isoformat() if latest else None,
            'timing_minutes': {k: round(v / 60, 1) for k, v in timed.items()} if any(timed.values()) else {},
            'cooldown_minutes': round(cooling / 60, 1),
            'unattributed_minutes': int(max(0, (end-start).total_seconds()-covered-cooling) // 60)
            if start and intervals and not partial_timing else None,
            'expected': len(settings.accounts) + 1, 'last_progress_at': last.isoformat() if last else None,
            'minutes_since_progress': int((min(cutoff, now) - last).total_seconds() // 60) if last else None,
            'elapsed_minutes': int(((finish or min(cutoff, now)) - start).total_seconds() // 60) if start else None,
            'wake_delay_minutes': int((start - due).total_seconds() // 60) if start else None,
            'all_frozen_at': finish.isoformat() if finish else None}


def _report_current(account):
    revision = account.get('report_revision')
    return type(revision) is int and revision > 0 and revision == account.get('last_rendered_revision')


def _statement_report(account, day, now, *, phase=None):
    statement = _session(account, day).get('statement')
    if not statement:
        return _view('WAITING_UPSTREAM', '等待该交易日账单')
    processed = _instant(statement.get('processed_at'))
    if not processed or processed > now:
        return _view('UNKNOWN', '账单记录时点无法确认')
    published = _instant(phase.get('finished_at')) if phase else None
    if not _report_current(account) and (not published or published < processed):
        return _view('WAITING_UPSTREAM', '等待共享报告确认最新修订')
    if statement.get('requires_restatement'):
        detail = '共享报告已展示账单，账单待重述'
    elif statement.get('accounting_status') == 'COMPLETE' and statement.get('valuation_status') == 'FINAL':
        detail = '共享报告已展示最终日结'
    else:
        detail = '共享报告已展示暂估账单'
    return _view('COMPLETE', detail, started_at=phase.get('started_at') if phase else None,
                 finished_at=phase['finished_at'] if published and published >= processed else None)


def _strategy_four_plan_report(account, plan):
    if plan['state'] == 'MISSED':
        return _view('NOT_REQUIRED', '已过截止且未冻结计划，无规划后报告')
    if plan['state'] != 'COMPLETE':
        return _view('WAITING_UPSTREAM', '等待计划冻结')
    if not _report_current(account):
        return _view('WAITING_UPSTREAM', '等待共享报告确认最新修订')
    return _view('COMPLETE', '共享报告已展示冻结计划')


def build_status(settings, *, now=None, journal=None, calendar=None, ledger_facts=None,
                 process_probe=None, scheduler_info=None, native_sample=...):
    """Read operational facts and construct today's timeline; never run business work."""
    if native_sample is ...:
        native_sample = capture_native_sample(settings.root)
    now = aware_time(now or datetime.now(TZ)).astimezone(TZ)
    today = now.date().isoformat()
    schedule_config = settings.raw['schedule']
    window = automatic_window(now, schedule_config)
    daily_at = _at(today, schedule_config['daily_start'])
    calendar_error = None
    try:
        source = calendar if calendar is not None else MarketDataService(settings.root).calendar(
            knowledge_cutoff=now.isoformat())
        if hasattr(source, 'ready'):
            source = source.data if source.ready else []
        elif isinstance(source, dict):
            source = source.get('data', []) if source.get('state') == 'READY' else []
        cal = TradingCalendar(source)
        schedule = plan_schedule(now, source, **{key: schedule_config[key] for key in (
            'daily_start', 'plan_cutoff', 'awake_check_minutes')})
        trading = cal.days.get(today)
        following = cal.next_session(today)
        next_session = following.data if following.ready else None
        ready = schedule['state'] == 'READY' and trading is not None and next_session is not None
    except Exception:
        cal, schedule, trading, next_session, ready = None, {}, None, None, False
        calendar_error = 'CALENDAR_UNAVAILABLE'
    completed = _day(schedule.get('completed_session'))
    target = _day(schedule.get('planning_target'))
    day = today if trading else completed
    next_target = next_session if trading else target
    morning = today if trading else target
    before_eod = trading is True and now < daily_at
    requested = list(dict.fromkeys(value for value in (today, completed, day, target, next_target, morning) if value))
    try:
        facts = ledger_facts if ledger_facts is not None else read_runtime_facts(settings, requested, sampled_at=now)
        accounts = facts.get('accounts', [])[:MAX_ACCOUNTS]
    except Exception:
        facts, accounts = {'state': 'UNKNOWN'}, []
    journal_error = False
    try:
        raw = (WorkflowJournal(settings).read_current() if journal is None
               else journal.read_current() if hasattr(journal, 'read_current')
               else journal.read() if hasattr(journal, 'read') else journal)
        if (not isinstance(raw, dict) or not isinstance(raw.get('runs', {}), dict)
                or raw.get('schema_version', 1) != 1):
            raise ValueError('流程日志无效')
        current = _current_run(raw, now, process_probe or _probe)
        phases = _phase_rows(raw, current, now)
    except Exception:
        raw, phases, journal_error = {}, [], True
        current = {**_current_run({}, now, _probe), 'state': 'UNKNOWN', 'label': '流程状态无法确认'}
    active = {}
    for row in phases:
        if row['run_id'] == raw.get('current'):
            active[(row['phase'], row['session'], row['target_session'], row['account_id'])] = row
    pending = [row for row in active.values() if row['state'] == 'RUNNING']
    if current['state'] == 'RUNNING' and pending:
        row = max(pending, key=lambda value: value['recorded_at'])
        current.update(phase=row['phase'], label=TITLES[row['phase']] + '进行中',
                       phase_started_at=row['started_at'])
        if row['phase'] == 'data':
            attempt = raw['runs'][raw['current']]['attempts'][-1]
            activity = _collection_activity(settings, attempt.get('metadata', {}).get('invocation'),
                                            _instant(row['started_at']), now)
            if activity:
                current['label'] = '补采数据 · ' + activity
    elif current['state'] == 'RUNNING':
        activity = active_delivery_verification(settings, raw, current, now)
        current.update(activity or {'label': '后台运行中，当前阶段尚未明确'})

    optional = None
    try:
        configured = options(settings)
    except ValueError:
        configured = None
        optional = _view('UNKNOWN', '策略四配置待核')
    s4_identity = configured[0] if configured else None
    s4_account = next((row for row in accounts if row.get('account_id') == s4_identity), None) if s4_identity else None
    if s4_identity:
        saved = {}
        if completed and target and journal is None:
            from china_stock_sim.market.disclosure_collect import resource_balance, state_value
            try:
                state = state_value(settings.root / 'data/state/disclosures' / f'target-{target}.json', {})
                last = state.get('last_result', {})
                if state.get('as_of') == completed and state.get('target') == target and last.get('end', '') <= today:
                    saved = _disclosure_progress({**last, **resource_balance(state)})
                    saved['latest_collection_gaps'] = saved.get('missing_windows', [])
                    saved.update({k: last[k] for k in ('directories_complete', 'directories_required')
                                  if type(last.get(k)) is int})
            except (OSError, ValueError, TypeError, KeyError):
                pass
        optional = _strategy_four_view(s4_identity, s4_account, phases, completed, target, now, saved=saved)
        timing = ((raw.get('evenings', {}).get(target, {}).get('frozen_plan_stages') or {}).get(s4_identity) or {})
        first, last = _instant(timing.get('started_at')), _instant(timing.get('finished_at'))
        frozen = _instant(optional.get('finished_at'))
        if (optional['state'] == 'COMPLETE' and first and last and frozen and first <= frozen <= last <= now
                and type(timing.get('elapsed_ms')) is int and timing['elapsed_ms'] >= 0):
            optional['elapsed_ms'] = timing['elapsed_ms']
        retained = raw.get('evenings', {}).get(target, {}).get('s4_history', [])
        if retained and all(_instant(r.get('last_at')) and _instant(r['last_at']) <= now for r in retained):
            optional['history'] = [{'mark': [_reason(r['mark'][0]), *[
                n if type(n) is int else None for n in r['mark'][1:3]]], 'first_at': _iso(r['first_at']),
                'last_at': _iso(r['last_at']), 'rounds': r['rounds']} for r in retained[-64:]
                if isinstance(r.get('mark'), list) and len(r['mark']) == 3 and type(r.get('rounds')) is int]
    public_accounts = []
    primary_accounts = []
    for account in accounts:
        identity = _text(account.get('account_id'), 128)
        name = _text(_session(account, today).get('display_name') or identity, 80)
        public_accounts.append({'account_id': identity, 'display_name': name,
            'strategy_id': _text(account.get('strategy_id'), 80),
            'state': 'READY' if account.get('state') == 'READY' else 'UNKNOWN',
            **{key: _day(account.get(key)) for key in ('simulation_start_session', 'settled_through',
                                                     'valued_through', 'restate_from')},
            **{key: account.get(key) if type(account.get(key)) is int else None
               for key in ('account_revision', 'report_revision', 'last_rendered_revision')}})
        if account.get('strategy_id') != 'S4':
            primary_accounts.append((account, public_accounts[-1]))
    def cycle_nodes(day, next_target, morning, before_eod):
        nodes = []
        next_plans = {}
        for node_id in ('morning_plan', 'data', 'month_end', 'input_review', 'settlement',
                        'report_daily', 'next_plan', 'report_plan', 'backup'):
            node_day, node_target = day, next_target
            per_account = []
            if node_id in {'morning_plan', 'next_plan'}:
                node_target = morning if node_id == 'morning_plan' else next_target
                previous = cal.previous_session(node_target) if cal and node_target else None
                node_day = previous.data if previous and previous.ready else None
            gate = (_view('UNKNOWN', '日历或日期范围无法确认') if not ready else
                    _view('UNKNOWN', '账本摘要无法确认') if facts.get('state') not in {'READY', 'PARTIAL'} else
                    _view('UNKNOWN', '流程日志无法确认') if journal_error else None)
            if gate is None and node_id != 'morning_plan' and before_eod:
                gate = _view('SCHEDULED', '等待今日18:10后的实际市场事实')
            if node_id == 'month_end' and ready:
                boundary = cal.is_month_end(day)
                if boundary.ready and not boundary.data:
                    gate = _view('NOT_REQUIRED', '该业务日不是月末最后交易日')
                    month = _day(schedule.get('last_completed_month_end'))
                    historical = _latest(phases, 'month_end', month) if month and month != day else None
                    if historical and _phase_view(historical, now)['state'] not in {'COMPLETE', 'NOT_REQUIRED'}:
                        node_day, node_target = month, historical['target_session']
                        gate = _phase_view(historical, now)
                        gate['detail'] = f'补办 {month} 月末维护；' + gate['detail']
            if node_id in {'data', 'month_end'} and not settings.raw['market']['enabled']:
                gate = _view('DISABLED', '市场采集功能未启用')
            if node_id in {'morning_plan', 'next_plan', 'input_review', 'settlement', 'report_daily', 'report_plan'}:
                for account, public in primary_accounts:
                    scope = node_target if node_id in {'morning_plan', 'next_plan', 'report_plan'} else day
                    account_gate = _account_gate(account, scope)
                    value = account_gate or gate
                    if value is None:
                        if node_id in {'morning_plan', 'next_plan'}:
                            value = _plan(account, node_target, node_day, phases, now, settings)
                        elif node_id == 'settlement':
                            value = (_settlement(account, day, phases, now) if settings.raw['execution']['enabled']
                                     else _view('DISABLED', '执行功能未启用'))
                        elif node_id == 'input_review':
                            value = (_input_review_view(raw.get('tasks', {}), phases, account, day, next_target, now)
                                     if settings.raw['execution']['enabled'] else _view('DISABLED', '执行功能未启用'))
                        else:
                            phase = _latest(phases, node_id, day, target=next_target if node_id == 'report_plan'
                                            else None, account=account['account_id'])
                            value = _phase_view(phase, now, fallback='WAITING_UPSTREAM')
                            if node_id == 'report_daily' and (s4_account and phase is None or value['state'] == 'COMPLETE'):
                                value = _statement_report(account, day, now, phase=value if phase else None)
                            if node_id == 'report_plan' and (s4_account and phase is None or value['state'] == 'COMPLETE'):
                                plan = next_plans[account['account_id']]
                                if plan['state'] == 'MISSED':
                                    value = _view('NOT_REQUIRED', '已过截止且未冻结计划，无规划后报告')
                                elif plan['state'] != 'COMPLETE':
                                    value = _view('WAITING_UPSTREAM', '等待计划冻结')
                                elif not _report_current(account):
                                    value = _view('WAITING_UPSTREAM', '等待共享报告确认最新修订')
                                elif phase is None:
                                    value = _view('COMPLETE', '共享报告已展示冻结计划')
                    value = {**value, 'account_id': public['account_id'], 'display_name': public['display_name']}
                    if node_id == 'settlement':
                        value['phases'] = _settlement_phases(
                            account['account_id'], day, phases, now, value, gate or account_gate)
                    if node_id == 'next_plan':
                        next_plans[account['account_id']] = value
                    per_account.append(value)
                if s4_identity:
                    if node_id in {'morning_plan', 'next_plan'}:
                        same_cycle = (node_day, node_target) == (completed, target)
                        value = optional if same_cycle and gate is None else _strategy_four_view(
                            s4_identity, s4_account, phases, node_day, node_target, now, node_gate=gate)
                        if node_id == 'next_plan':
                            next_plans[s4_identity] = value
                        per_account.append(value)
                    else:
                        scope = node_target if node_id == 'report_plan' else node_day
                        s4_gate = _strategy_four_account_gate(s4_account, scope) or gate
                        value = s4_gate
                        if node_id in {'input_review', 'settlement'} and value is None:
                            if not settings.raw['execution']['enabled']:
                                s4_gate = value = _view('DISABLED', '执行功能未启用')
                            elif node_id == 'settlement':
                                value = _settlement(s4_account, scope, phases, now, exact_account=True)
                            else:
                                value = _input_review_view(raw.get('tasks', {}), phases, s4_account, scope,
                                                           next_target, now)
                        elif value is None:
                            value = (_strategy_four_plan_report(s4_account, next_plans[s4_identity])
                                     if node_id == 'report_plan' else _statement_report(s4_account, scope, now))
                        if node_id == 'settlement':
                            value = {**value, 'phases': _settlement_phases(
                                s4_identity, scope, phases, now, value, s4_gate, exact_account=True)}
                        per_account.append({**value, **_strategy_four_identity(s4_identity, s4_account, scope)})
                # Account errors must stay visible even if peers are simply waiting for 18:10.
                overall = (gate if gate and not any(row['state'] in {'UNKNOWN', 'FAILED', 'INTERRUPTED'}
                                                    for row in per_account) else _combine(per_account))
            else:
                overall = gate or _phase_view(_latest(phases, node_id, day), now)
            node = {'id': node_id, 'title': TITLES[node_id], **overall,
                    'scheduled_at': _at(node_day, '18:10').isoformat() if node_day else None,
                    'deadline_at': _at(node_target, '09:00').isoformat() if node_target
                        and node_id in {'morning_plan', 'next_plan'} else None,
                    'session': node_day, 'target_session': node_target, 'accounts': per_account}
            if node_id == 'backup' and gate is None:
                sample = _latest(phases, 'backup', day)
                if sample:
                    result = sample.get('result') or {}
                    node['backup_observation'] = {
                        'reason': result.get('reason'), 'phase': result.get('verification_phase'),
                        'result_state': result.get('state'),
                        'progress': result.get('verification_progress') or {},
                        'observed_at': sample.get('recorded_at'), 'source_state': sample.get('source_state')}
                    node['backup_observation']['last_progress_at'] = next((
                        row['recorded_at'] for row in reversed(phases)
                        if row['phase'] == 'backup' and row['session'] == day and
                        (row['result'].get('verification_progress') or {}).get('units_this_call', 0) > 0), None)
            if node_id == 'month_end':
                child = (overall if overall['state'] in {'SCHEDULED', 'DISABLED', 'NOT_REQUIRED'} else
                         _view('COMPLETE', '由本月完整维护回执确认') if overall['state'] == 'COMPLETE' else
                         _view('UNKNOWN', '整体维护尚未完成；没有独立子阶段完成证据'))
                node['details'] = [
                    {'id': 'old_pool_data', 'title': 'D旧池维护', **(child if overall['state'] in {
                        'SCHEDULED', 'DISABLED', 'NOT_REQUIRED', 'COMPLETE'} else
                        _phase_view(_latest(phases, 'data', node_day), now, fallback='UNKNOWN'))},
                    {'id': 'selection', 'title': '月末选池及历史准备', **child},
                    {'id': 'new_pool_data', 'title': 'N新池显式补缺（行情仍截止D）', **child},
                ]
            if (window['quiet'] and node_id != 'morning_plan'
                    and node.get('state') in {'SCHEDULED', 'PENDING', 'WAITING_UPSTREAM',
                                              'WAITING_DATA', 'COOLDOWN'}):
                resume = _instant(window['next_allowed_at'])
                retry = _instant(node.get('next_retry_at'))
                resume = max(resume, retry) if retry else resume
                state = 'COOLDOWN' if node['state'] == 'COOLDOWN' else 'SCHEDULED'
                node.update(state=state, label=LABELS[state],
                            detail=f'自动业务避让至{window["quiet_end"]}，随后首次检查继续；' + node['detail'],
                            next_retry_at=resume.isoformat())
            nodes.append(node)
        return nodes

    nodes = cycle_nodes(day, next_target, morning, before_eod)
    if not ready:
        summary = _view('UNKNOWN', '缺少可确认的交易日历；不按星期猜测业务日期')
    elif journal_error or facts.get('state') not in {'READY', 'PARTIAL'}:
        summary = _view('UNKNOWN', '无法确认流程或账本状态')
    elif current['state'] in {'RUNNING', 'INTERRUPTED', 'UNKNOWN'}:
        summary = _view(current['state'], f'本轮业务日 {current["session"] or "未知"}；'
                        + ('今日仍待18:10收盘处理' if before_eod else '各账户业务完成情况见节点'))
    elif not accounts:
        summary = _view('NOT_REQUIRED', '没有已登记账户，不自动开户或激活')
    elif not any(row.get('simulation_start_session') for row in accounts):
        summary = _view('DISABLED', '账户尚未激活观察')
    elif window['quiet']:
        summary = _view('SCHEDULED', f'自动业务{window["quiet_start"]}—{window["quiet_end"]}跳过；'
                        '到期工作在窗口结束后的首次检查或开机继续，不标记业务完成',
                        next_retry_at=window['next_allowed_at'])
    elif before_eod:
        summary = _view('SCHEDULED', '等待今日18:10收盘处理；历史运行完成不代表今日已日结')
    else:
        summary = _combine(nodes[1:], unit='项')
        if trading is False:
            summary['detail'] = f'非交易日，维护业务日 {day or "未知"}；' + summary['detail']
    if facts.get('accounts_truncated'):
        summary = _view('UNKNOWN', '账户数量超过本页显示上限，不能据此确认全部完成')
    maintenance = _maintenance(settings)
    if maintenance['active'] is True:
        summary = _view('MAINTENANCE', '处于明确维护窗口；下方保留真实业务状态')
    elif maintenance['state'] == 'UNKNOWN':
        summary = _view('UNKNOWN', '维护状态无法确认；下方保留已读取业务事实')
    evening = _evening(settings, raw, phases, accounts, completed, target, now, optional)
    latest_native, native_problem = None, None
    if ready:
        from china_stock_sim.readiness.domain import calendar_window
        try:
            native_window = calendar_window(source, now, schedule=schedule_config)
            latest_native = _current_native_sample(settings, native_sample, native_window, now)
            if latest_native and latest_native['state'] == 'READY':
                proof = (evening or {}).get('delivery_evidence') or {}
                latest_native['shutdown_confirmed'] = bool((
                    latest_native.get('generation') and latest_native['generation'] == proof.get('generation')
                    and proof.get('complete') is True and proof.get('coverage_complete') is True
                    and evening.get('necessary_end_at') and latest_native['target_session'] == evening.get('target')))
            elif not latest_native and isinstance(native_sample, dict):
                checked = _instant(native_sample.get('observed_at'))
                expiry = _instant(native_sample.get('expires_at'))
                if (checked and checked <= now and expiry and expiry <= now and native_sample.get('test_instance') is False
                        and native_sample.get('financial_write') is False
                        and native_sample.get('business_session') == native_window['business_session']
                        and native_sample.get('target_session') == native_window['target_session']):
                    native_problem = {'reason': 'EXPIRED', 'observed_at': checked.isoformat(), 'expires_at': expiry.isoformat()}
        except (TypeError, ValueError, OSError):
            pass
    if evening:
        # Daytime nodes can already describe tonight while the most recent financial outcome is last night's.
        evening['nodes'] = (nodes if (day, next_target, morning) == (completed, target, completed)
                            else cycle_nodes(completed, target, completed, False))
        evening['recovery_checks'] = []
        for account in accounts:
            phase = _latest(phases, 'recovery', completed, target=target, account=account['account_id'],
                            exact_account=True)
            if phase:
                evening['recovery_checks'].append({'account_id': account['account_id'], **_phase_view(phase, now)})
        prep = next((row for row in phases if row['phase'] == 'strategy_four'
                     and row['session'] == completed and row['target_session'] == target
                     and row['account_id'] == s4_identity and _instant(row['recorded_at']) <= now
                     and row['result'].get('reason') == 'S4_DISCLOSURE_PREPARATION'), None)
        if prep:
            evening['preparation'] = {k: prep[k] for k in ('started_at', 'finished_at', 'result')}
    from china_stock_sim.runtime.service_receipts import recent

    from .trading_diagnostics import trading_diagnostics

    service_receipts = recent(settings.root, now)
    _previous_work_limit((service_receipts.get('workflow') or {}).get('previous'), raw, now)
    return {'schema_version': 1, 'sampled_at': now.isoformat(), 'timezone': 'Asia/Shanghai',
        'service_receipts': service_receipts, 'trading_diagnostics': trading_diagnostics(phases, completed, target, optional),
        'today': today, 'calendar': {'state': 'READY' if ready else 'UNKNOWN',
            'is_trading_day': trading, 'completed_session': completed, 'planning_target': target,
            'next_session': next_session, 'next_business_at': (_at(today if trading else next_session,
                '18:10').isoformat() if trading or next_session else None),
            'next_check_at': _iso(schedule.get('next_check_at')), 'reason': calendar_error},
        'automatic_execution': window,
        'summary': summary, 'scheduler': _schedulers(settings, scheduler_info),
        'current_run': current, 'nodes': nodes, 'accounts': public_accounts,
        'evening': evening, 'native_current': latest_native, **({'native_problem': native_problem} if native_problem else {}),
        **({'strategy_four': optional} if optional is not None else {}),
        'freshness': {'local_stale_after_seconds': 1800}, 'maintenance': maintenance,
        'publication': _publication(settings, now),
        'limits': {'account_limit': MAX_ACCOUNTS, 'phase_limit': MAX_PHASES,
                   'accounts_truncated': bool(facts.get('accounts_truncated'))}}
