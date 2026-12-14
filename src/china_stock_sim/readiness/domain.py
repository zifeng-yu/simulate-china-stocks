"""Pure calendar and readiness presentation for the local evening lamp."""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from china_stock_sim.common.fees import aware_time
from china_stock_sim.market.calendar import TradingCalendar
from china_stock_sim.scheduler.planning import automatic_window

TZ = ZoneInfo('Asia/Shanghai')
LABELS = {'READY': '可关机', 'WORKING': '业务处理中', 'WAITING': '尚未就绪',
          'BLOCKED': '需要处理', 'UNKNOWN': '待核查'}
MESSAGES = {
    'DAYTIME_WINDOW': '今日18:10起核查日终账务和下一交易日计划',
    'CALENDAR_UNAVAILABLE': '真实交易日历或下一交易日无法确认',
    'ACCOUNT_MISSING': '配置账户不存在', 'ACCOUNT_STRATEGY_MISMATCH': '账户策略身份不符',
    'ACCOUNT_NOT_ACTIVE_FOR_DAY': '账户尚未覆盖本业务日的观察起点',
    'CONTINUOUS_WATERMARK_PENDING': '连续账务或估值水位尚未覆盖本业务日',
    'FINAL_STATEMENT_PENDING': '本业务日日结尚未达到COMPLETE/FINAL',
    'RESTATEMENT_PENDING': '相关账单仍待重述',
    'HISTORICAL_ORDERS_PENDING': '本业务日及以前还有未终结订单',
    'TAX_OBLIGATION_PENDING': '存在待核或待缴的税款义务',
    'SHARE_ALLOCATION_PENDING': '权益股份成本仍待分配',
    'DUE_ENTITLEMENT_PENDING': '本业务日已到期的权益仍未到账',
    'ENTITLEMENT_KIND_UNKNOWN': '权益类别无法确认，不能判断到期义务',
    'CASH_RESERVATION_UNFUNDED': '当前现金不足以覆盖冻结预留与已知税负',
    'CORPORATE_ACTION_PENDING': '存在影响本周期的未决权益事项',
    'FROZEN_AND_MISSED_CONFLICT': '同一目标日既有冻结计划也有最终缺单登记，业务需核验原件',
    'MISSED_CUTOFF': '本目标日已登记截止缺单',
    'MODEL_RETRY_AUTHORIZED': '已授权模型续办，目标计划尚未冻结',
    'MODEL_EVIDENCE_UNKNOWN': '模型续办或尝试记录待核',
    'MODEL_PLANNING_FAILED': '模型规划失败，当前目标尚未交付',
    'NEXT_PLAN_PENDING': '下一交易日尚无合法冻结计划',
    'WAITING_FREEZE_CONFIRMATION': '该户冻结提交尚未取得截止前独立见证，等待业务核对',
    'PROOF_MISSING': '本版快速核验证明尚未取得',
    'PROOF_DEPENDENCY_CHANGED': '快速证明引用的文件身份已变化，等待重新核验',
    'PROOF_UNCONFIRMED': '现有快速证明未通过核对', 'PROOF_READ_FAILED': '快速证明读取失败',
    'PLAN_PROOF_UNAVAILABLE': '冻结计划的既有完整性证明缺失或已失效',
    'DECISION_PROOF_UNAVAILABLE': '冻结决策的既有完整性证明缺失或已失效',
    'BUSINESS_REVIEW_UNAVAILABLE': '近期业务回执尚不能确认本周期复核已完成',
    'NEW_FACTS_PENDING_REVIEW': '新市场事实尚待业务复核',
    'FINANCIAL_WRITER_ACTIVE': '账本写入正在进行，稍后再检查',
    'WORKFLOW_ACTIVE': '业务阶段仍在处理',
    'WRITER_IDENTITY_UNKNOWN': '当前写入者或阶段无法可靠确认',
    'JOURNAL_AFTER_SAMPLE': '流程记录晚于本次采样时刻，等待下一次一致核查',
    'INPUT_CHANGED_DURING_PROBE': '采样期间状态变化，等待下一次一致核查',
    'MAINTENANCE_ACTIVE': '项目正在维护',
    'MAINTENANCE_UNKNOWN': '维护状态无法确认',
    'WAITING_BUSINESS_WINDOW': '自动业务处于配置的避让时段',
    'LEDGER_UNAVAILABLE': '本地账本暂不可读',
    'MARKET_UNAVAILABLE': '本地市场索引暂不可读',
    'JOURNAL_UNAVAILABLE': '本地业务阶段记录暂不可读',
    'FINANCIAL_OR_REPORT_PENDING': '等待本期账务、计划或终版报告',
    'BACKUP_DELIVERY_PENDING': '本期恢复点待办',
    'CAPTURE_OBLIGATION_HISTORY_UNAVAILABLE': '当期恢复点义务清单待核',
    'CAPTURE_OBLIGATION_MISMATCH': '当期恢复点登记与义务清单待核',
    'NECESSARY_END_PENDING': '等待当期必要业务正常结束的回执',
    'DELIVERY_EVIDENCE_UNAVAILABLE': '缺少本期有效的交付核查记录',
    'DELIVERY_VERSIONS_CHANGED': '账户修订已变化，正在复核当期交付',
    'DELIVERY_DEPENDENCIES_CHANGED': '当期制品、恢复点或必要运行回执需重新核验',
    'PROBE_FAILED': '本次只读核查未能完成',
    'ACCOUNT_CONFIGURATION_INVALID': '三个原账户的配置身份无法确认',
    'S4_CONFIGURATION_INVALID': '策略四启用账户或阶段预算配置无效',
}


def reason(code):
    return {'code': code, 'message': MESSAGES.get(code, '持久化事实或证据不一致，需核查（' + code + '）')}


def calendar_window(rows, now, *, schedule=None):
    now = aware_time(now).astimezone(TZ)
    calendar = TradingCalendar(rows)
    today = now.date().isoformat()
    if today not in calendar.days:
        raise ValueError('missing calendar')
    daytime = calendar.days[today] and time(9) <= now.time() < time(18, 10)
    if calendar.days[today] and (daytime or now.time() >= time(18, 10)):
        day = today
    else:
        previous = calendar.previous_session(today)
        if not previous.ready:
            raise ValueError('missing previous session')
        day = previous.data
    following = calendar.next_session(day)
    if not following.ready:
        raise ValueError('missing next session')
    target = following.data
    boundaries = [now + timedelta(seconds=90),
                  datetime.combine(now.date() + timedelta(days=1), time(), TZ),
                  datetime.fromisoformat(target + 'T09:00:00+08:00')]
    window = automatic_window(now, schedule or {})
    if 'quiet_start' in window:
        boundaries.extend(datetime.combine(now.date(), time.fromisoformat(window[key]), TZ)
                          for key in ('quiet_start', 'quiet_end'))
    if calendar.days[today]:
        boundaries.extend(datetime.combine(now.date(), t, TZ) for t in (time(9), time(18, 10)))
    expires = min(value for value in boundaries if value > now)
    return {'business_session': day, 'target_session': target,
            'daytime': daytime, 'expires_at': expires.isoformat(),
            'quiet_until': window['quiet_end'] if window['quiet'] else None}


def envelope(now, window=None):
    now = aware_time(now).astimezone(TZ)
    window = window or {}
    return {'schema_version': 1, 'state': 'UNKNOWN', 'label': LABELS['UNKNOWN'],
            'business_session': window.get('business_session'), 'target_session': window.get('target_session'),
            'sampled_at': now.isoformat(), 'expires_at': window.get('expires_at', (now + timedelta(seconds=30)).isoformat()),
            'accounts': [], 'reasons': [], 'optional_work': []}


def evaluate(facts, now, window, *, operational=None):
    output = envelope(now, window)
    if window['daytime']:
        return {**output, 'label': '待晚间', 'reasons': [reason('DAYTIME_WINDOW')]}
    for row in facts['accounts']:
        codes = list(dict.fromkeys([*row['reasons'], *([row['proof_status']] if row.get('proof_status') else [])]))
        ready = row['state'] == 'READY' and not codes
        plan = row.get('plan') or {}
        basis = '首个交易日' if row.get('first_target') else '日结完成；下一交易日'
        plan_summary = ('已冻结合法空计划' if plan.get('status') == 'EMPTY'
                        else f"已冻结{plan['order_count']}笔订单" if plan.get('status') == 'FROZEN' else '')
        booked = row.get('booked_plan') or {}
        if not plan_summary and booked:
            plan_summary = '账本已登记空计划' if booked.get('status') == 'EMPTY' else '账本已登记冻结计划'
        summary = (basis + plan_summary if ready else '；'.join(
            part for part in [plan_summary, *(reason(code)['message'] for code in codes)] if part))
        if row.get('model_planning'):
            from china_stock_sim.common.model_status import model_label

            model = model_label(row['model_planning'])
            if model:
                others = [reason(code)['message'] for code in codes
                          if code not in {'MODEL_RETRY_AUTHORIZED', 'MODEL_PLANNING_FAILED', 'MODEL_EVIDENCE_UNKNOWN'}]
                summary = '；'.join([model, *others])
        output['accounts'].append({'account_id': row['account_id'], 'ready': ready,
                                   'summary': summary, 'reasons': [reason(code) for code in codes],
                                   'account_revision': row.get('account_revision'), 'report_revision': row.get('report_revision'),
                                   'booked_plan': booked or None, 'plan_verified': plan.get('status') in {'EMPTY', 'FROZEN'},
                                   'reviewed_at': row.get('reviewed_at'),
                                   'market_watermark': row.get('market_watermark'), 'scope': row.get('scope')})
    op = operational or {'state': 'READY', 'reasons': [], 'optional_work': []}
    output['optional_work'] = op.get('optional_work', [])
    output['reasons'] = [reason(code) for code in op.get('reasons', [])]
    states = {row['state'] for row in facts['accounts']} | {op['state']}
    if 'BLOCKED' in states:
        state = 'BLOCKED'
    elif 'UNKNOWN' in states:
        state = 'UNKNOWN'
    elif op['state'] == 'WORKING':
        state = 'WORKING'
    elif op['state'] != 'READY' or not output['accounts'] or not all(row['ready'] for row in output['accounts']):
        state = 'WAITING'
    else:
        state = 'READY'
    if state == 'WAITING' and window.get('quiet_until'):
        output['reasons'].append({'code': 'WAITING_BUSINESS_WINDOW',
                                  'message': f"自动业务避让至{window['quiet_until']}"})
    return {**output, 'state': state, 'label': LABELS[state]}
