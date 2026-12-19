"""Public, bounded local shutdown-readiness query; no business or cache writes."""

import traceback
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic

from china_stock_sim.common.fees import aware_time
from china_stock_sim.common.strategy_four_runtime import options
from china_stock_sim.ledger.readiness import read_facts
from china_stock_sim.market.calendar import TradingCalendar
from china_stock_sim.market.readiness_calendar import dependencies_current, read_calendar
from china_stock_sim.readiness import probe
from china_stock_sim.readiness.domain import TZ, calendar_window, envelope, evaluate, reason


def _with_strategy_four(result, account, *, item=None, issue=None, combined=None):
    if account is None and issue is None:
        return result
    entry = item or {'account_id': account or 'S4', 'ready': False,
                     'summary': reason(issue)['message'], 'reasons': [reason(issue)]}
    overall = combined or result
    if item is None and result['state'] == 'READY':
        overall = {**overall, 'state': 'UNKNOWN', 'label': '待核查'}
    return {**overall, 'accounts': result['accounts'], 'primary_state': result['state'],
            'strategy_four': entry}


def _four_revision_rows(rows):
    return (isinstance(rows, list) and len(rows) == 4
            and all(isinstance(r, list) and len(r) == 3 and isinstance(r[0], str) and r[0]
                    and all(type(n) is int and n >= 0 for n in r[1:]) for r in rows)
            and len({r[0] for r in rows}) == 4)


def build_status(settings, now=None):
    """Keep the optional timing read out of the authoritative readiness decision."""
    value = _read_status(settings, now)
    if value.get('business_session') and value.get('target_session'):
        from china_stock_sim.runtime.net_display import target_timing, timing_text

        metric = target_timing(settings.root, value['business_session'], value['target_session'],
                               value['sampled_at'])
        value['net_timing_label'] = timing_text(metric)
    if value.get('target_session') and value.get('business_session'):
        from .delivery import read_summary
        try:
            now = aware_time(value['sampled_at'])
            summary = read_summary(settings, value['business_session'], value['target_session'], now)
            last = summary.get('last_delivered_at')
            if last and aware_time(last) <= now:
                value['last_delivered_at'] = last
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            pass
    archive_generation = value.pop('_archive_generation', None)
    if value.get('state') == 'READY':
        if value.get('strategy_four') is None:
            value['label'] = '三户交易就绪'
            value['shutdown_scope'] = 'THREE_ACCOUNT_FINANCIAL'
        else:
            from .delivery import current_delivery
            rows = [*value['accounts'], value['strategy_four']]
            versions = sorted([r['account_id'], r.get('account_revision'), r.get('report_revision')] for r in rows)
            delivery = current_delivery(settings, value['business_session'], value['target_session'],
                                        aware_time(value['sampled_at']))
            value['financial_ready'] = True
            # Positive shutdown and quantified outstanding work both belong to one financial revision.
            if delivery.get('shutdown_ready') or delivery.get('reason') in (
                    'BACKUP_DELIVERY_PENDING', 'NECESSARY_END_PENDING', 'FINANCIAL_OR_REPORT_PENDING'):
                reported = delivery.get('delivery_versions')
                if not _four_revision_rows(versions) or not _four_revision_rows(reported):
                    delivery = {**delivery, 'shutdown_ready': False, 'reason': 'DELIVERY_EVIDENCE_UNAVAILABLE',
                                'pending_items': ['本次检查与上次样本缺少可比对的完整四户修订，等待本期交付进度复核']}
                elif sorted(reported) != versions:
                    delivery = {**delivery, 'shutdown_ready': False, 'reason': 'DELIVERY_VERSIONS_CHANGED',
                                'pending_items': ['上次样本的账户范围或修订与本次不同，等待当前修订复核']}
            if archive_generation and delivery.get('shutdown_ready') and delivery.get('generation') != archive_generation:
                delivery = {**delivery, 'shutdown_ready': False, 'reason': 'DELIVERY_DEPENDENCIES_CHANGED',
                            'pending_items': []}
            if delivery.get('shutdown_ready'):
                if archive_generation:
                    value['optional_work'] = ['本期交付已完成，后台正在复验其他已封口恢复点，已保存进度可续办']
                value['shutdown_generation'] = delivery['generation']
            else:
                code = delivery.get('reason', 'DELIVERY_EVIDENCE_UNAVAILABLE')
                issue = reason(code)
                pending = delivery.get('pending_items') or []
                if pending:
                    issue['message'] += '：' + '、'.join(pending)
                state = 'UNKNOWN' if code in ('DELIVERY_EVIDENCE_UNAVAILABLE', 'DELIVERY_DEPENDENCIES_CHANGED',
                                              'DELIVERY_VERSIONS_CHANGED') else 'WAITING'
                value.update(state=state, label='本期交付待核' if state == 'UNKNOWN' else '本期交付待办',
                             reasons=[issue])
    return value


def _read_status(settings, now=None):
    if now is not None:
        return _sample(settings, aware_time(now).astimezone(TZ))
    started = monotonic()
    result = _sample(settings, datetime.now(TZ))
    transient = {'INPUT_CHANGED_DURING_PROBE', 'JOURNAL_AFTER_SAMPLE'}
    if (result['state'] == 'UNKNOWN' and monotonic() - started < 2
            and any(item.get('code') in transient for item in result['reasons'])):
        # Restart every guard at the new wall time, including the trading window.
        # Leave time for the native caller's eight-second timeout.
        return _sample(settings, datetime.now(TZ))
    return result


def _window_calendar(root, now):
    """Read adjacent sessions with their intervening days, widening only for long closures."""
    today = now.date()

    def read(radius):
        return read_calendar(root, knowledge_cutoff=now.isoformat(),
            start=(today - timedelta(days=radius)).isoformat(),
            end=(today + timedelta(days=radius)).isoformat())

    radius = 14
    nearby = read(radius)
    if not nearby.ready:
        return nearby
    days = TradingCalendar(nearby.data).days
    # A gap is missing evidence. Only an uninterrupted run of published
    # non-trading days can require the original full range. Never splice reads.
    for direction in (-1, 1):
        if all(days.get((today + timedelta(days=direction * step)).isoformat()) is False
               for step in range(1, radius + 1)):
            return read(370)
    return nearby


def native_context(settings, sampled_at):
    """Independent, read-only authority for a native READY candidate."""
    now = aware_time(sampled_at).astimezone(TZ)
    primary = {a.id: a.strategy for a in settings.accounts}
    if primary != {'S1': 'S1', 'S1-LT': 'S1-LT', 'LLM': 'LLM-Daily'}:
        raise ValueError('ACCOUNT_CONFIGURATION_INVALID')
    extra = options(settings)
    calendar = _window_calendar(settings.root, now)
    if not calendar.ready:
        raise ValueError('CALENDAR_UNAVAILABLE')
    window = calendar_window(calendar.data, now, schedule=settings.raw['schedule'])
    context = {**window, 'expected_accounts': sorted([*primary, *([extra[0]] if extra else [])]),
               'sampled_at': now.isoformat()}
    from .delivery import current_delivery

    context['delivery'] = current_delivery(settings, window['business_session'], window['target_session'], now)
    if not dependencies_current(settings.root, calendar) or options(settings) != extra:
        raise ValueError('INPUT_CHANGED_DURING_PROBE')
    return context


def _sample(settings, now):
    result = envelope(now)
    try:
        configured = options(settings)
        account = configured[0] if configured else None
        invalid = None
    except ValueError:
        account, invalid = None, 'S4_CONFIGURATION_INVALID'
    try:
        if (len(settings.accounts) != 3 or {s.id: s.strategy for s in settings.accounts}
                != {'S1': 'S1', 'S1-LT': 'S1-LT', 'LLM': 'LLM-Daily'}):
            return {**result, 'reasons': [reason('ACCOUNT_CONFIGURATION_INVALID')]}
        variant = {'extra_account': account} if account else {}
        market_variant = {'separate_disclosures': True} if account else {}
        calendar = _window_calendar(settings.root, now)
        if not calendar.ready:
            return _with_strategy_four({**result, 'reasons': [reason('CALENDAR_UNAVAILABLE')]},
                                       account, issue=invalid or ('CALENDAR_UNAVAILABLE' if account else None))
        window = calendar_window(calendar.data, now, schedule=settings.raw['schedule'])
        result = envelope(now, window)
        if window['daytime']:
            waiting = {**evaluate({'accounts': []}, now, window), 'accounts': [
                {'account_id': spec.id, 'ready': False, 'summary': reason('DAYTIME_WINDOW')['message'],
                 'reasons': [reason('DAYTIME_WINDOW')]} for spec in settings.accounts]}
            return _with_strategy_four(waiting, account, issue=invalid or ('DAYTIME_WINDOW' if account else None))
        day, target = window['business_session'], window['target_session']
        before_market = probe.market_version(settings, now, **market_variant)
        before_journal = dict(probe.journal_facts(settings, day, target, now, **variant))
        before_archive = before_journal.pop('archive_target', None)
        before_maintenance = probe.maintenance(settings)
        before_locks = probe.locks(settings)
        facts = read_facts(settings, day, target, now, **variant)
        after = read_facts(settings, day, target, now, **variant)
        after_market = probe.market_version(settings, now, **market_variant)
        after_journal = dict(probe.journal_facts(settings, day, target, now, **variant))
        after_archive = after_journal.pop('archive_target', None)
        after_maintenance = probe.maintenance(settings)
        after_locks = probe.locks(settings)
        if (facts['fingerprint'] != after['fingerprint'] or before_market != after_market
                or before_journal != after_journal or before_locks != after_locks
                or before_maintenance != after_maintenance
                or not dependencies_current(settings.root, calendar)):
            issue = 'INPUT_CHANGED_DURING_PROBE'
            return _with_strategy_four({**result, 'reasons': [reason(issue)]}, account,
                                       issue=invalid or (issue if account else None))
        for row in facts['accounts']:
            review = before_journal['reviews'].get(row['account_id'])
            if row.get('first_target'):
                review = before_journal['first_target_review']
            watermark = (before_market['primary_latest_at'] if account and row['account_id'] != account
                         else before_market['latest_at'])
            row.update(reviewed_at=review.isoformat() if review else None,
                       market_watermark=watermark.isoformat() if watermark else None,
                       scope='GLOBAL_ALL' if row['account_id'] == account or not account else 'GLOBAL_EXCLUDING_S4_DISCLOSURES')
            if review is None:
                row['reasons'].append('BUSINESS_REVIEW_UNAVAILABLE')
            elif watermark is None or watermark > review:
                row['reasons'].append('NEW_FACTS_PENDING_REVIEW')
        operation = probe.operational(before_journal, before_locks, before_maintenance)
        primary_operation = operation
        if before_journal.get('primary_tail_safe') and not before_journal['tail_safe']:
            primary_operation = probe.operational({**before_journal, 'tail_safe': True}, before_locks, before_maintenance)
        primary = evaluate({'accounts': [row for row in facts['accounts'] if row['account_id'] != account]},
                           now, window, operational=primary_operation)
        if account:
            combined = evaluate(facts, now, window, operational=operation)
            item = next(row for row in combined['accounts'] if row['account_id'] == account)
            if any(r['code'] == 'NEW_FACTS_PENDING_REVIEW' for r in item['reasons']):
                reviewed = before_journal['reviews'].get(account)
                latest = before_market['latest_at']
                if reviewed and latest:
                    item['summary'] += f"。上次复核 {reviewed:%m-%d %H:%M:%S}，最新事实 {latest:%m-%d %H:%M:%S}"
            observation = before_journal.get('s4_collection_observation')
            if observation and any(r['code'] == 'NEXT_PLAN_PENDING' for r in item['reasons']):
                detail = {'DISCOVERY_COVERAGE_PENDING': '公告目录仍缺资料',
                          'WAIT_FOR_WINDOW_CAPACITY_OR_SOURCE': '等待目录额度或来源恢复',
                          'TARGET_BUDGET_EXHAUSTED': '目标日公告额度已用完，等待新证据',
                          'WAIT_FOR_NEW_DISCLOSURE_OR_DATE': '等待新公告或下个日期窗口',
                          'DOCUMENT_FIELDS_PENDING': '公告正文字段待核',
                          'MARKET_INPUT_NOT_COMPLETE': '行情或权益未齐，等待补采',
                          'SOURCE_COOLDOWN': '数据来源冷却，等待重试'}
                stamp = aware_time(observation['at']).astimezone(TZ)
                item['summary'] += f"；{stamp:%m-%d %H:%M}采集回执：{detail[observation['reason']]}"
            result = _with_strategy_four(primary, account, item=item, combined=combined)
        else:
            result = _with_strategy_four(primary, account, issue=invalid)
        if operation.get('archive_generation'):
            rows = [*result['accounts'], result['strategy_four']]
            if result['state'] == 'READY' and all(row.get('plan_verified') is True for row in rows):
                result['_archive_generation'] = operation['archive_generation']
            elif result['state'] == 'READY':
                result.update(state='WORKING', label='业务处理中', reasons=[reason('WORKFLOW_ACTIVE')])
        if result['state'] == 'WORKING' and before_archive and before_archive == after_archive:
            result['archive_target'] = before_archive
        return result
    except probe.JournalChanged as exc:
        issue = exc.reason_code
        return _with_strategy_four({**result, 'reasons': [reason(issue)]}, account,
                                   issue=invalid or (issue if account else None))
    except Exception as exc:
        # No exception text, source data, paths outside this project, or credentials.
        # Failure diagnostics remain finite and observable without writing logs.
        frames = [{'file': Path(frame.filename).name, 'line': frame.lineno, 'function': frame.name}
                  for frame in traceback.extract_tb(exc.__traceback__)[-12:]]
        diagnostic = {'exception_type': type(exc).__name__, 'component': 'readiness', 'stack': frames}
        if isinstance(exc, probe.sqlite3.Error):
            code = getattr(exc, 'sqlite_errorcode', None)
            name = getattr(exc, 'sqlite_errorname', None)
            diagnostic.update(sqlite_code=code & 255 if type(code) is int else None,
                              sqlite_extended_code=code, sqlite_name=name)
            if any(frame['function'] == 'market_version' for frame in frames):
                diagnostic['component'] = 'market_version'
        return _with_strategy_four({**result, 'reasons': [reason('PROBE_FAILED')],
            'diagnostic': diagnostic},
            account, issue=invalid or ('PROBE_FAILED' if account else None))
