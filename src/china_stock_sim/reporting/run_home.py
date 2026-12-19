"""A small, portable operational homepage. Rendering never runs business work."""

import json
from datetime import datetime, timedelta
from html import escape

STATE_LABELS = {
    'SCHEDULED': '待定时运行', 'PENDING': '等待前序步骤', 'WAITING': '等待处理',
    'WAITING_DATA': '等待数据', 'COOLDOWN': '等待重试', 'BUSY': '账本繁忙，等待续办', 'RUNNING': '运行中',
    'COMPLETE': '运行完成', 'COMPLETED': '运行完成', 'READY': '已就绪',
    'FROZEN': '计划已冻结', 'FAILED': '运行失败', 'PARTIAL': '部分完成',
    'INTERRUPTED': '运行中断', 'DISABLED': '未启用', 'NOT_REQUIRED': '本日无需执行',
    'NOT_APPLICABLE': '无需执行', 'SKIPPED': '已跳过', 'UNKNOWN': '状态待确认',
    'MISSED': '已过截止时间', 'MISSED_CUTOFF': '已过截止时间',
    'MAINTENANCE': '维护中', 'NOT_STARTED': '尚未运行', 'IDLE': '等待下一次检查',
}
PHASE_LABELS = {
    'calendar': '核对交易日历', 'data': '采集与补齐数据', 'month_end': '月末换池',
    'input_review': '复查迟到数据', 'recovery': '恢复历史待办', 'settlement': '账户结算',
    'entitlements_before': '处理到期权益', 'execution': '撮合原冻结计划',
    'entitlements_after': '处理权益与税款', 'close': '日结与估值',
    'report_daily': '更新当日交易看板', 'plan': '生成或恢复策略计划',
    'report_plan': '更新下一日计划', 'backup': '校验与保存备份',
}


def _text(value, limit=800):
    if value is None:
        return ''
    return escape(str(value)[:limit], quote=True)


def _label(row):
    return row.get('label') or STATE_LABELS.get(row.get('state'), '状态待确认')


def _tone(state):
    if state in {'COMPLETE', 'COMPLETED', 'READY', 'FROZEN'}:
        return 'success'
    if state == 'RUNNING':
        return 'active'
    if state in {'FAILED', 'INTERRUPTED', 'MISSED', 'MISSED_CUTOFF'}:
        return 'error'
    if state in {'WAITING', 'WAITING_DATA', 'COOLDOWN', 'BUSY', 'PARTIAL', 'MAINTENANCE'}:
        return 'warning'
    return 'neutral'


def _badge(row):
    return (f'<span class="badge {_tone(row.get("state"))}" '
            f'data-state="{_text(row.get("state"))}">{_text(_label(row), 100)}</span>')


def _date(value):
    return f'<time data-iso="{_text(value)}">{_text(value or "—")}</time>'


def _minute(value):
    return f'{value:g} 分钟' if type(value) in (int, float) else '待确认'


def _account_rows(accounts, *, frozen=(), disclosure=None):
    facts = {row['account_id']: row for row in frozen}
    parts = []
    for item in accounts[:100]:
        identity = item.get('account_id')
        data = facts.get(identity) or {}
        detail = _text(item.get('detail'))
        if data.get('frozen_at'):
            orders = data.get('order_count')
            detail = (f'冻结于 {_date(data["frozen_at"])} · '
                      + ('合法空计划' if orders == 0 else f'{orders} 笔订单' if type(orders) is int else '订单数待核'))
        elif data.get('missed_at'):
            detail = f'缺单登记于 {_date(data["missed_at"])}'
        phases = item.get('phases', [])
        if isinstance(phases, dict):
            phases = [{'phase': key, **value} for key, value in phases.items() if isinstance(value, dict)]
        stages = ' → '.join(_text(PHASE_LABELS.get(p.get("phase"), p.get("title", "处理步骤")))
                            + ' ' + _text(_label(p)) for p in phases[:8])
        more = ''
        if data and not data.get('frozen_at') and data.get('state') != 'MISSED':
            more = (f'<p>账务输入复查 {_text(STATE_LABELS.get(data.get("input_state"), "待核"))} · '
                    f'评估 {_text(STATE_LABELS.get(data.get("assessment_state"), "待核"))}</p>')
            if data.get('same_wait_minutes') is not None:
                more += '<p>此项等待 ' + _minute(data['same_wait_minutes']) + '</p>'
        name = item.get('display_name') or identity
        if disclosure and disclosure.get('account_id') == identity:
            if '策略四' not in name:
                name += ' · 策略四'
            more += _disclosure(disclosure)
        parts.append(f'<div class="account-row"><div><strong>{_text(name)}</strong>'
                     f'<p>{detail}</p>' + (f'<p>{stages}</p>' if stages else '') + more + '</div>'
                     + _badge(item) + '</div>')
    return ''.join(parts)


def _scope_detail(node):
    times = [('最早开始', 'scheduled_at'), ('截止', 'deadline_at'), ('开始', 'started_at'),
             ('结束', 'finished_at'), ('可重试', 'next_retry_at')]
    timing = ' · '.join(label + ' ' + _date(node[key]) for label, key in times if node.get(key))
    children = ''.join('<p>' + _text(child.get('title')) + ' · ' + _text(_label(child)) + '</p>'
                       for child in (node.get('details') or [])[:8])
    return (f'<p>{_text(node.get("detail"))}</p>' if node.get('detail') else '') + (
        f'<p class="timing">{timing}</p>' if timing else '') + children


def _milestones(evening):
    stats = evening.get('statistics') or {}
    metrics = ' · '.join(label + ' ' + _minute(evening[key]) for key, label in (
        ('delivery_minutes', '开跑至全交付'), ('tail_minutes', '齐冻后收尾')) if evening.get(key) is not None)
    counts = (f'已观察 {stats.get("nights", 0)} 晚 · 齐冻 {stats.get("successful", 0)} 晚'
              f' · 登记缺单 {stats.get("missed_accounts", 0)} 户次')
    if not all(type(stats.get(k)) is int for k in ('nights', 'successful', 'missed_accounts')):
        counts = '历史次数待核'
    if stats.get('history_unavailable'):
        counts = '历史汇总暂不可读，仅显示本次可核对的记录'
    for prefix, title in [('', '齐冻'), ('delivery_', '全交付')]:
        if prefix + 'p50' in stats:
            counts += f' · {title} P50 / P90：{stats[prefix+"p50"]} / {stats[prefix+"p90"]} 分钟'
    return ('<p>同目标历史首次可关机 ' + _date(evening.get('first_green_at')) + ' · 全交付确认 '
            + _date(evening.get('delivered_at')) + '</p>' + (f'<p>{metrics}</p>' if metrics else '')
            + '<p>' + counts + '</p>')


def _node_html(key, title, state, brief, body, scheduled=None):
    return (f'<li class="node" data-node="{_text(key)}" data-planned-at="{_text(scheduled)}">'
            f'<details data-section="{_text(key)}"><summary><span class="stage-title">{_text(title)}</span>'
            f'<span class="stage-brief">{brief}</span>{_badge(state)}<span class="chevron" aria-hidden="true">⌄</span>'
            f'</summary><div class="stage-body">{body}</div></details></li>')


def _group_state(rows):
    order = ('FAILED', 'INTERRUPTED', 'MISSED', 'UNKNOWN', 'RUNNING', 'COOLDOWN', 'WAITING_DATA',
             'WAITING_UPSTREAM', 'WAITING', 'PARTIAL', 'PENDING', 'SCHEDULED', 'COMPLETE', 'DISABLED')
    return next((r for state in order for r in rows if r.get('state') == state), rows[0])


def _timeline(status, nodes):
    evening = status.get('evening') or {}
    nodes = evening.get('nodes') or nodes
    lookup = {n.get('id'): n for n in nodes}
    rows = []
    if evening:
        start = evening.get('started_at')
        prep = evening.get('preparation')
        detail = ('<p>应启动 ' + _date(evening.get('due_at')) + ' · 实际开跑 ' + _date(start)
                  + ' · 到期至开跑 ' + _minute(evening.get('wake_delay_minutes')) + '</p>')
        if prep:
            result = prep['result']
            detail += ('<p>首片公告请求 ' + _text(result.get('requests_this_run')) + ' 次 · 返回 '
                       + _date(prep.get('finished_at')) + '</p>')
        else:
            retained = next((r for r in (status.get('strategy_four') or {}).get('history', [])
                             if r['mark'][0] == 'S4_DISCLOSURE_PREPARATION'), None)
            detail += ('<p>首轮公告准备已记录 ' + _date(retained['first_at']) + '</p>'
                       if retained else '<p>首轮公告准备尚无独立回执。</p>')
        labels = {'local': '本机', 'source': '来源调用', 'model': '模型调用', 'sleep': '运行中休眠'}
        times = ' · '.join(label + ' ' + _minute(evening['timing_minutes'][k]) for k, label in labels.items()
                           if k in evening.get('timing_minutes', {}))
        if evening.get('partial_timing'):
            detail += '<p>较早的运行记录已归档，当前采样无法统计整晚运行和空闲时长。</p>'
        else:
            detail += ('<p>已观测流程 ' + _minute(evening.get('observed_run_minutes')) + ' · 轮间冷却 '
                       + _minute(evening.get('cooldown_minutes')) + ' · 调度间隔或待定位 '
                       + _minute(evening.get('unattributed_minutes')) + '</p>')
        if times:
            detail += f'<p>{times}</p>'
        rows.append(_node_html('start', '核对日历与首轮公告准备',
                               {'state': 'COMPLETE', 'label': '已启动'} if start else
                               {'state': 'PENDING', 'label': '待确认启动'},
                               '实际开跑 ' + _date(start) if start else '等待首轮记录', detail))
    for node in nodes:
        key = node.get('id')
        if key in ('month_end', 'report_daily') and ('data' if key == 'month_end' else 'report_plan') in lookup:
            continue
        state = node
        title = node.get('title') or key
        brief = _text(node.get('detail'))
        body = _scope_detail(node)
        accounts = node.get('accounts') or []
        if key == 'input_review' and evening:
            checks = {r['account_id']: r.get('input_coverage', {}) for r in evening.get('accounts', [])}
            proven = sum(r.get('covered') is True for r in checks.values())
            required = evening.get('expected')
            stale = sum(r.get('covered') is False for r in checks.values())
            unknown = required - proven - stale
            brief = (f'当前输入覆盖待核 {unknown}/{required} 户' if unknown == required else
                     f'已核覆盖 {proven}/{required} 户' + (f' · 待复查 {stale} 户' if stale else '')
                     + (f' · 水位待核 {unknown} 户' if unknown else ''))
            if required != proven:
                state = {'state': 'WAITING', 'label': '当前覆盖待核'}
            for acc in accounts:
                review = checks.get(acc.get('account_id'), {})
                body += ('<p>' + _text(acc.get('account_id')) + ' · 最近业务回执 ' + _date(acc.get('finished_at'))
                         + ' · 已核水位 ' + _date(review.get('reviewed_at')) + ' · 市场水位 ' + _date(review.get('watermark'))
                         + (' · 检测到市场更新，等待判定对该户的影响' if review.get('covered') is False else '') + '</p>')
        elif key == 'morning_plan' and evening:
            title = '复查到期旧单与历史欠账'
            checks = evening.get('recovery_checks') or []
            state = _group_state(checks) if checks else {'state': 'UNKNOWN', 'label': '复查待确认'}
            if state.get('state') == 'COMPLETE':
                state = {**state, 'label': '已记录复查'}
            brief = (f'本周期已记录 {len(checks)} 户复查' if checks else '尚无分户复查记录')
            body = ''.join('<p>' + _text(r['account_id']) + ' · 最近复查 ' + _text(_label(r))
                           + ' ' + _date(r.get('finished_at') or r.get('started_at')) + '</p>' for r in checks)
            body += '<h4>供撮合的原冻结计划 · ' + _text(node.get('target_session')) + '</h4>'
        elif key == 'data' and 'month_end' in lookup:
            title = '检查共享行情与月末数据'
            month = lookup['month_end']
            state = _group_state([node, month])
            brief = _text(state.get('detail') or ('共享行情已齐' if node.get('state') == 'COMPLETE'
                            and month.get('state') == 'NOT_REQUIRED' else _label(state)))
            if '本轮实际请求' in brief and '实际发出' not in brief:
                brief = brief.replace('本轮实际请求', '阶段请求计数')
                if '分项待核' not in brief:
                    brief += ' · 成功与失败分项待核'
            if node.get('state') == 'RUNNING' and state is node:
                active = status.get('current_run') or {}
                observed = active.get('label', '') if active.get('phase') == 'data' and active.get('session') == node.get('session') else ''
                brief = _text(observed if observed.startswith('补采数据') else '正在检查行情和缺口')
            body += '<h4>' + _text(month['title']) + ' · ' + _text(_label(month)) + '</h4>' + _scope_detail(month)
        elif key == 'next_plan' and evening and node.get('target_session') == evening.get('target'):
            title = '评估策略并冻结下一交易日计划'
            extra = status.get('strategy_four') or {}
            brief = '四户均已冻结' if evening['frozen'] == evening['expected'] else f'待确认 {evening["expected"] - evening["frozen"]} 户'
            pending = [r for r in evening['accounts'] if not r.get('frozen_at')]
            if len(pending) == 1:
                row = pending[0]
                brief = _text(row['account_id']) + (' 截止缺单' if row.get('reason') == 'MISSED_CUTOFF' or row.get('missed_at') else ' ' + _text(row.get('detail')))
                if row['account_id'] == extra.get('account_id'):
                    gaps = extra.get('latest_collection_gaps') or extra.get('missing_windows') or []
                    if gaps:
                        brief += ' · 最近采集缺 ' + _text('、'.join(
                            g['date'][5:] + ' ' + {'SH': '沪市', 'SZ': '深市'}[g['market']] for g in gaps[:2]))
                    elif extra.get('missing_documents'):
                        brief += f' · {len(extra["missing_documents"])} 份正文待核'
            body = (f'<p>{len(accounts)} 个账户 · 目标日 {_text(evening["target"])} · 截止 {_date(evening["cutoff"])}</p>'
                    + '<p>最近规划进展 ' + _date(evening.get('last_progress_at')) + ' · 开跑至齐冻或观察边界 '
                    + _minute(evening.get('elapsed_minutes')) + '</p>'
                    + _account_rows(accounts, frozen=evening['accounts'], disclosure=extra))
            accounts = []
            for cap in evening.get('deliveries', []):
                body += '<p>备份捕获的账户报告修订 · ' + _text(' / '.join(f'{a} r{r}' for a, _, r in cap['versions'])) + ' · ' + _date(cap.get('captured_at')) + '</p>'
        elif key == 'report_plan' and 'report_daily' in lookup:
            title = '生成并确认交易报告'
            daily = lookup['report_daily']
            state = _group_state([daily, node])
            brief = '日结报告 ' + _text(_label(daily)) + ' · 计划报告 ' + _text(_label(node))
            daily_accounts = {r.get('account_id'): r for r in daily.get('accounts', [])}
            plan_accounts = {r.get('account_id'): r for r in accounts}
            revisions = {r['account_id']: r for r in evening.get('accounts', [])}
            body = '<p>日结报告归属 ' + _text(daily.get('session')) + ' · 计划报告归属 ' + _text(node.get('target_session')) + '</p>'
            for identity in dict.fromkeys([*daily_accounts, *plan_accounts]):
                row = plan_accounts.get(identity) or daily_accounts[identity]
                facts = revisions.get(identity)
                body += '<div class="account-row"><div><strong>' + _text(row.get('display_name') or identity) + '</strong>'
                for label, peer in [('日结', daily_accounts.get(identity)), ('计划', plan_accounts.get(identity))]:
                    if peer:
                        body += '<p>' + label + ' · ' + _text(peer.get('detail') or _label(peer)) + '</p>'
                if facts:
                    body += '<p>报告修订 · 已确认 ' + _text(facts['rendered_revision']) + ' / 应交 ' + _text(facts['report_revision']) + '</p>'
                body += '</div></div>'
            if not daily_accounts and not plan_accounts:
                body += _scope_detail(daily) + _scope_detail(node)
            accounts = []
        elif key == 'backup' and (evening or node.get('backup_observation')):
            evening = evening or {}
            title = '备份封口与关机就绪'
            if node.get('state') == 'COMPLETE':
                state = {**node, 'label': '备份步骤已完成'}
            brief = ('同目标全交付已确认' if evening.get('delivered_at') else
                     ('曾采样到可关机，完整交付待核' if evening.get('first_green_at') else '同目标关机就绪待确认'))
            observation = node.get('backup_observation') or {}
            progress = observation.get('progress') or {}
            reason = observation.get('reason')
            if node.get('state') in {'FAILED', 'UNKNOWN'}:
                brief = node.get('detail') or _label(node)
            elif reason == 'BACKUP_WINDOW_RESERVED':
                state = {**node, 'state': 'WAITING', 'label': '等待归档时窗'}
                brief = '本次保留办理时窗，下次调度重新检查'
            elif observation.get('result_state') == 'READY' and not evening.get('delivered_at'):
                state = {**node, 'label': '归档中'}
                brief = '已捕获账本，等待归档封口'
            elif reason in {'BACKUP_EVIDENCE_CHANGED', 'BACKUP_CAPTURE_RECHECK', 'BACKUP_IO_PENDING'}:
                state = {**node, 'label': '等待证据稳定'}
                brief = '下次调度复查同一恢复点'
            elif reason == 'BACKUP_VALIDATOR_RELEASE_CHANGED':
                state = {**node, 'state': 'WAITING', 'label': '等待新版续核'}
                brief = '验证器版本已切换，下一次调度核对已有凭证'
            elif (node.get('state') == 'RUNNING' and observation.get('source_state') == 'RUNNING'
                  and (status.get('current_run') or {}).get('phase') == 'backup_delivery_verification'):
                state = {**node, 'label': '正在核验'}
                brief = '当前自动核验片正在执行'
            elif reason == 'BACKUP_VERIFICATION_BUDGET_EXHAUSTED':
                state = {**node, 'state': 'WAITING', 'label': '等待续核'}
                brief = '上一自动核验片已用完预算，等待下一次调度'
            elif reason in {'BACKUP_ARCHIVE_IN_PROGRESS', 'BACKUP_CAPTURED_PENDING', 'BACKUP_OVERDUE'}:
                state = {**node, 'label': '归档中'}
                brief = '已捕获账本，等待归档封口'
            elif (reason == 'COMPLETE_BACKUP_ALREADY_EXISTS'
                  or (observation.get('result_state') == 'COMPLETE'
                      and node.get('state') == 'COMPLETE')):
                state = {**node, 'label': '备份步骤已完成'}
            if (node.get('state') == 'SCHEDULED' and node.get('next_retry_at')
                    and reason in {'BACKUP_ARCHIVE_IN_PROGRESS', 'BACKUP_CAPTURED_PENDING', 'BACKUP_OVERDUE'}):
                state = {**node, 'state': 'WAITING', 'label': '等待续办'}
                brief = '已捕获账本，最早 ' + _date(node['next_retry_at']) + ' 续办归档'
            captures = evening.get('deliveries', [])
            totals = evening.get('backup_counts') or {}
            if captures or totals:
                total = totals.get('total', len(captures))
                current_contract = totals.get('contract') == 'CURRENT_ARCHIVE_RECEIPTS'
                if current_contract:
                    verified = totals['verified']
                    unsealed = totals['unsealed']
                    historical_pending = totals['historical_pending']
                    counts = f'本周期 {total} 份 · {verified} 份经当前规则复验 · {unsealed} 份待确认封口'
                else:
                    verified = sum(cap.get('verification_state') == 'CURRENT' for cap in captures)
                    unsealed = sum(not cap.get('seal_confirmed') for cap in captures)
                    historical_pending = sum(bool(cap.get('verified_at')) and cap.get('verification_state') != 'CURRENT'
                                             for cap in captures)
                    counts = f'本周期 {total} 份 · 现行复验总数待核'
                on_demand = totals.get('on_demand', 0) if current_contract else 0
                sealed_pending = total - unsealed - verified - on_demand
                if on_demand:
                    counts += f' · {on_demand} 份历史修订恢复时复验'
                    historical_pending = max(0, historical_pending - on_demand)
                if sealed_pending and current_contract:
                    counts += f' · {sealed_pending} 份已封口待复验'
                if historical_pending:
                    counts += f' · 其中 {historical_pending} 份有历史验证记录'
                if unsealed and state.get('state') == 'COMPLETE':
                    state = {'state': 'WAITING', 'label': '仍有待封口备份'}
                elif sealed_pending and state.get('state') == 'COMPLETE':
                    if any(cap.get('current_revision') and cap.get('verification_state') == 'CURRENT' for cap in captures):
                        state = {**state, 'label': '最终修订已验证，中间修订另待复验'}
                    else:
                        state = {'state': 'WAITING', 'label': '最终修订恢复点待验证'}
                elif (state.get('state') == 'COMPLETE' and all('current_revision' in c for c in captures)
                      and not any(c['current_revision'] for c in captures)):
                    state = {'state': 'WAITING', 'label': '等待当前修订恢复点'}
                elif current_contract and total > 0 and verified == total and state.get('state') == 'COMPLETE':
                    state = {**state, 'label': '本周期备份已核'}
                show_reason = (node.get('next_retry_at') or node.get('state') in {'FAILED', 'UNKNOWN'}
                               or state.get('label') == '等待证据稳定')
                brief = counts + (' · ' + brief if show_reason else '')
            if progress:
                body += '<p>' + _text(' · '.join(str(v) for v in [
                    ('本轮核验 ' + str(progress['slice_elapsed_seconds']) + ' 秒')
                    if 'slice_elapsed_seconds' in progress else '',
                    ('新核 ' + str(progress['units_this_call']) + ' 项')
                    if 'units_this_call' in progress else '',
                    '证据变化，重核受影响部分' if progress.get('invalidation') else ''] if v)) + '</p>'
                if observation.get('last_progress_at'):
                    body += '<p>最近新增进度 ' + _date(observation['last_progress_at']) + '</p>'
                if progress.get('dependency_id'):
                    body += '<p>待复查证据 ' + _text(progress['dependency_id']) + '</p>'
            if captures or totals:
                body += '<p>恢复范围为账本和清单所列原件。可变行情索引需单独恢复。</p>'
            for cap in evening.get('deliveries', []):
                verified = cap.get('verification_state')
                historical = cap.get('historical_verified_at') or cap.get('verified_at')
                receipt = cap.get('verification_receipt') or {}
                if verified == 'CURRENT':
                    state_label = '当前规则已验证可恢复'
                elif verified == 'RULES_CHANGED':
                    state_label = '原已核，规则已变待复验'
                elif verified in {'SEAL_UNCONFIRMED', 'RECEIPT_UNCONFIRMED', 'RULES_UNCONFIRMED'}:
                    state_label = '封口或复验凭证待核'
                elif cap.get('seal_confirmed'):
                    state_label = '已封口待复验'
                elif historical:
                    state_label = '原已核，当前封口及规则待核'
                else:
                    state_label = '已保存核验进度' if cap.get('last_progress_at') else '待确认封口'
                if verified != 'CURRENT' and receipt.get('state') in {'WAITING','INTEGRITY_ERROR','FAILED'}:
                    state_label += ' · ' + ('复验待续办' if receipt['state'] == 'WAITING' else '复验未通过')
                if historical:
                    state_label += ' · 历史首次验证 ' + _date(historical)
                if 'current_revision' in cap:
                    state_label = ('当前修订 · ' if cap['current_revision'] else '中间修订 · ') + state_label
                identity = str(cap.get('backup_id') or '')[-12:]
                versions = ' / '.join(f'{a} r{r}' for a, _, r in cap['versions'])
                body += '<p>' + _text(f'{identity} · {versions} · {state_label}') + ' · '
                body += _text(f"已核 {cap.get('units_completed', 0)} 项，用时 {cap.get('active_ms', 0) // 1000} 秒")
                if receipt:
                    body += ' · 自动复验 ' + _date(receipt.get('checked_at'))
                    if receipt.get('reason'):
                        body += ' · ' + _text(receipt['reason'])
                    if receipt.get('next_retry_at'):
                        body += ' · 最早重试 ' + _date(receipt['next_retry_at'])
                body += (' · 最近回执 ' + _date(cap['last_progress_at']) if cap.get('last_progress_at') else '') + '</p>'
            indicator = evening.get('indicator') or {}
            labels = {'READY': '可关机', 'WORKING': '业务处理中', 'WAITING': '尚未就绪',
                      'BLOCKED': '需要处理', 'UNKNOWN': '待核查', 'DAYTIME': '待晚间'}
            label = labels.get(indicator.get('state'), '待核查') if indicator.get('fresh') else '缺少有效期内回执'
            body += '<p>首页采样时的菜单栏 · ' + label + (' · ' + _date(indicator['observed_at'])
                    if indicator.get('observed_at') else '') + '</p>' + _milestones(evening)
        if accounts:
            body += f'<p>{len(accounts)} 个账户</p>' + _account_rows(accounts)
        rows.append(_node_html(key, title, state, brief, body, node.get('scheduled_at')))
    return ''.join(rows)


def _disclosure(extra):
    gaps = [f"{row['market']} {row['date']}" for row in extra.get('missing_windows', [])
            if isinstance(row, dict) and 'market' in row and 'date' in row]
    docs = [' / '.join(map(str, row)) for row in extra.get('missing_documents', []) if isinstance(row, list)]
    wake = {'NEW_WINDOW_PROOF_OR_TARGET_CUTOFF': '新目录证明到达或到达目标日截止',
            'NEW_SOURCE_OR_DOCUMENT_REQUIRED': '取得新的公告正文或来源核对证据后',
            'WAIT_FOR_WINDOW_CAPACITY_OR_SOURCE': '目录请求额度足够或来源恢复后',
            'WAIT_FOR_NEW_DISCLOSURE_OR_DATE': '公告更新或跨到新自然日',
            'MARKET_DAY_NOT_COMPLETE': '收盘数据到期后', 'TRADING_CALENDAR': '交易日历就绪后',
            'NEXT_ELIGIBLE_TICK': '下一可用调度时点', 'TARGET_BUDGET_EXHAUSTED': '新证据或目标日截止'}
    collection = {'PARTIAL': '部分完成', 'COMPLETE': '已完成', 'UNCHANGED': '复用已核结果',
                  'WAITING_DATA': '等待数据', 'SKIPPED': '已跳过'}
    detail = [('公告采集', collection.get(extra.get('collection_state'))),
              ('缺目录', '、'.join(gaps)), ('待核正文', '、'.join(docs)),
              ('剩余批次', extra.get('remaining_batches')), ('截止前复查条件' if extra.get('state') == 'MISSED' else '下次复查', wake.get(extra.get('wake_condition')))]
    if extra.get('state') == 'COMPLETE':
        ms = extra.get('elapsed_ms')
        detail.append(('冻结阶段用时', f'{ms / 1000:.2f} 秒' if type(ms) is int else '未留存可核对的起止时间'))
    if type(extra.get('directories_complete')) is int and type(extra.get('directories_required')) is int:
        detail.append(('沪深目录已核', f"{extra['directories_complete']} / {extra['directories_required']} 个窗口"))
    for key, title in [('remaining_directory_requests', '剩余目录请求'), ('remaining_seconds', '剩余采集秒数'),
                       ('remaining_pdf_bytes', '剩余正文字节'), ('remaining_market_requests', '剩余行情补采请求'),
                       ('remaining_pdf_requests', '剩余正文请求'), ('candidate_count', '候选数'),
                       ('document_count', '已核正文数'), ('next_retry_at', '最早重试')]:
        detail.append((title, extra.get(key)))
    if extra.get('latest_collection_gaps'):
        detail.append(('上次实际采集仍缺', '、'.join(r['market'] + ' ' + r['date']
                      for r in extra['latest_collection_gaps'])))
    labels = {'COVERAGE_GAP': '公告目录未核齐', 'DOCUMENT_PENDING': '缺少可核正文',
              'DISCLOSURE_INPUT_PENDING': '策略所需公告尚未核实',
              'DOCUMENT_FIELDS_PENDING': '正文字段待核', 'MISSING_PDF_ROUTE': '公告缺附件地址',
              'PDF_PARSER_UNAVAILABLE': '本机缺少正文解析器', 'RELATED_DOCUMENT_UNCONFIRMED': '关联更正待核',
              'MARKET_INPUT_NOT_COMPLETE': '价量或权益待补', 'MARKET_WRITER_BUSY': '本机行情写锁占用'}
    detail.append(('阻塞事项', labels.get(extra.get('blocker'))))
    for item in extra.get('required_evidence') or ():
        if item.get('reason') == 'DISCLOSURE_INPUT_PENDING' and item.get('scope'):
            detail.append(('公告待核证券', ' / '.join(map(str, item['scope']))))
    detail.append(('程序失败原因', extra.get('failure_code')))
    for source, state in extra.get('source_status', {}).items():
        detail.append((source, {'RECEIVED': '已返回', 'SOURCE_TIMEOUT_OR_UNAVAILABLE': '超时或暂不可用',
                                'SOURCE_UNAVAILABLE': '未返回可用数据', 'SOURCE_REJECTED': '请求被拒绝'}.get(state, state)))
    for source, stamp in extra.get('source_cooldowns', {}).items():
        detail.append((source + ' 冷却至', stamp))
    for p in extra.get('pages', []):
        detail.append(('分页', f"{p['source']} {' '.join(p['scope'])} · 已取 {p['processed']} / {p.get('expected') or '未知'}"))
    reasons = {**wake, 'DISCOVERY_COVERAGE_PENDING': '公告目录待补', 'TARGET_BUDGET_EXHAUSTED': '目标日采集额度已用完',
               'DISCLOSURE_INPUT_PENDING': '策略所需公告尚未核实', 'DISCLOSURE_COLLECTION_COMPLETE': '公告采集已完成',
               'MISSED_CUTOFF': '已过计划截止', 'S4_PRIMARY_WORK_PENDING': '该轮调度优先处理原账户',
               'S4_DISCLOSURE_PREPARATION': '首轮公告准备', 'FROZEN': '已冻结',
               'FROZEN_PLAN_EXISTS': '复用已有冻结计划'}
    changes = ''.join('<p>' + _date(r['first_at']) + ' — ' + _date(r['last_at']) + ' · '
                      + _text(reasons.get(r['mark'][0], r['mark'][0])) + (f' · 目录 {r["mark"][1]}/{r["mark"][2]}' if r['mark'][1] is not None else '') + f' · {r["rounds"]} 次观察</p>' for r in extra.get('history', []))
    fields = ''.join('<p>' + label + ' ' + _text(v, 4096) + '</p>' for label, v in detail if v or v == 0)
    if fields and extra.get('state') == 'MISSED':
        fields = '<h4>' + ('截止缺单' if extra.get('reason') == 'MISSED_CUTOFF' else '已过截止，登记待核') + ' · 最近采集记录</h4>' + fields
    return fields + ('<details data-section="disclosure-history"><summary>查看进展与等待记录</summary>'
                     + changes + '</details>' if changes else '')


_TRANSPORT_STEPS = {'NONE': '尚无步骤证实', 'INSPECT': '检查远端', 'REMOTE': '执行远端命令',
    'VERIFY_CURRENT': '核对现行版本', 'STAGING': '准备暂存位置', 'TRANSFER': '传输文件',
    'ACTIVATE': '激活版本', 'SWITCH': '切换版本指针', 'VERIFY_STAGED': '核验暂存内容'}
_REMOTE_CHECKS = {'ENTRY': '远端入口', 'CURRENT_POINTER': '现行指针', 'CURRENT_PERMISSIONS': '现行权限',
    'CURRENT_MANIFEST': '现行清单', 'CURRENT_MEMBERS': '现行文件成员', 'STAGING_DIRECTORY': '暂存目录',
    'PUBLISH_LOCK': '发布锁', 'STAGED_MEMBERS': '暂存文件成员', 'STAGED_PERMISSIONS': '暂存权限',
    'EXISTING_RELEASE': '已有版本', 'CURRENT_SWITCH': '现行版本切换'}
_TRANSPORT_REASONS = {
    'SSH_PERMISSION_DENIED': 'SSH 认证被拒', 'HOST_KEY_REJECTED': '主机密钥校验失败',
    'DNS_LOOKUP_FAILED': '域名解析失败', 'CONNECTION_REFUSED': '连接被拒绝', 'SOCKET_TIMEOUT': '连接或收发超时',
    'CONNECTION_LOST': '连接中断', 'NETWORK_UNREACHABLE': '网络不可达',
    'FILESYSTEM_FULL_REPORTED': '工具报告存储空间不足', 'REMOTE_COMMAND_MISSING': '缺少远端命令',
    'FILESYSTEM_PERMISSION_DENIED': '文件操作权限不足', 'CHECKSUM_MISMATCH_REPORTED': '工具报告校验和不一致',
    'REMOTE_POINTER_INVALID': '远端版本指针无效', 'REMOTE_PUBLISH_BUSY': '远端发布任务占用',
    'REMOTE_VERIFICATION_FAILED': '远端校验失败', 'TRANSFER_IO_ERROR': '传输读写失败',
    'RSYNC_PARTIAL_TRANSFER': '文件仅部分传输', 'SUBPROCESS_SIGNALED': '工具进程收到终止信号',
    'COMMAND_UNAVAILABLE': '本地命令不可用', 'REMOTE_COMMAND_FAILED': '远端命令失败，细因未获证实',
    'TOOL_PROCESS_TIMEOUT': '工具进程达到限时', 'TRANSFER_COMMAND_FAILED': '传输命令失败，细因未获证实',
    'TRANSPORT_CAUSE_UNREPORTED': '传输失败，细因未获证实'}


def _transfer_failure(tool):
    tool = tool if isinstance(tool, dict) else {}
    if tool.get('tool') not in {'SSH', 'RSYNC'}:
        return '<div><dt>传输失败原因</dt><dd>缺少可核工具回执，细因待核</dd></div>'
    stage = _TRANSPORT_STEPS.get(tool.get('operation'), '阶段待核')
    prior = _TRANSPORT_STEPS.get(tool.get('last_confirmed_step'), '步骤待核')
    cause = _TRANSPORT_REASONS.get(tool.get('reason'), '当前回执未记录可核细因')
    parts = [tool['tool'], stage, '最近已核步骤 ' + prior, cause]
    check = _REMOTE_CHECKS.get(tool.get('remote_check'))
    if check:
        parts.append('远端核对位置 ' + check)
    for field, label in (('tool_exit_code', '命令退出码'), ('tool_signal', '终止信号'), ('timeout_seconds', '超时秒数')):
        if type(tool.get(field)) is int:
            parts.append(f'{label} {tool[field]}')
    return '<div><dt>传输失败位置</dt><dd>' + ' · '.join(map(_text, parts)) + '</dd></div>'


def _previous_workflow_exit(code, receipt, current, sampled_at):
    # The latest launchd exit alone does not identify a business outcome.
    if (code != 2 or receipt.get('exit_code') != 2 or receipt.get('state') != 'PARTIAL'
            or not receipt.get('id') or not receipt.get('run_id')):
        return ''
    try:
        start = datetime.fromisoformat(receipt['start'])
        end = datetime.fromisoformat(receipt['end'])
        sampled = datetime.fromisoformat(sampled_at)
        if not (start.tzinfo and end.tzinfo and sampled.tzinfo and start <= end <= sampled):
            return ''
        if current and (current.get('id') == receipt['id'] or not end <= datetime.fromisoformat(current['start']) <= sampled):
            return ''
    except (KeyError, TypeError, ValueError):
        return ''
    if (receipt.get('outcome') == 'SAFE_HANDOFF'
            and receipt.get('reason') == 'ARCHIVE_DELIVERY_VERIFICATION_PENDING'):
        return ' · 上轮已保存归档复验进度，剩余恢复点由下轮续办'
    if (receipt.get('outcome') == 'WAITING' and receipt.get('budget_exhausted') is True
            and type(receipt.get('pending_count')) is int and receipt['pending_count'] > 0):
        return ' · 上轮运行时限已到，' + str(receipt['pending_count']) + ' 项检查留待后续调用'
    return ''


def render_home(status, *, scope='local', cloud_publication=None):
    """One renderer serves the local file and the cloud's static index.html."""
    if scope not in {'local', 'cloud'}:
        raise ValueError('首页展示范围无效')
    nodes = status.get('nodes', [])
    if not isinstance(nodes, list) or len(nodes) > 30:
        raise ValueError('首页节点数量无效')
    source_time = status.get('sampled_at') or status.get('source_sampled_at')
    summary = status.get('summary') or {'state': 'UNKNOWN', 'label': '状态待确认'}
    calendar = status.get('calendar') or {}
    today = status.get('today', '')
    if isinstance(today, dict):
        today = today.get('date', '')
    trading_day = calendar.get('is_trading_day')
    day_label = '交易日' if trading_day is True else '非交易日' if trading_day is False else '交易日历待确认'
    calendar_note = (f'{day_label} · 最近可处理交易日 D：{calendar.get("completed_session") or "未知"}'
                     f' · 对应计划日 N：{calendar.get("planning_target") or "未知"}')
    current = status.get('current_run') or {}
    scheduler = status.get('scheduler') or {}
    workflow = scheduler.get('workflow', scheduler)
    monitor = scheduler.get('monitor', {})
    monitor_label = ('刷新任务已启用' if monitor.get('installed') and monitor.get('loaded')
                     and monitor.get('enabled') and not monitor.get('disabled')
                     else '刷新任务待确认')
    loaded = workflow.get('installed') and workflow.get('loaded') and workflow.get('enabled')
    schedule_label = '已启用' if loaded else '请检查调度状态'
    if workflow.get('disabled') is True:
        schedule_label = '定时触发已暂停'
    maintenance = status.get('maintenance') or {}
    if maintenance.get('active'):
        schedule_label = '维护中'
    running = current.get('state') == 'RUNNING'
    run_label = current.get('label') or (PHASE_LABELS.get(current.get('phase')) if running else None)
    run_label = run_label or STATE_LABELS.get(current.get('state'), '尚无运行记录')
    window = status.get('automatic_execution') or {}
    schedule_note = '18:10 日终到期 · 业务每 15 分钟检查 · 计划截止 09:00'
    if window.get('quiet_start') and window.get('quiet_end'):
        schedule_note += f' · {window["quiet_start"]}—{window["quiet_end"]}业务避让'
    elif window.get('quiet') is False:
        schedule_note += ' · 全天续办已到期任务'
    if loaded and window.get('quiet') and not running and not maintenance.get('active'):
        run_label = f'待{window["quiet_end"]}后首次检查继续'
    trade_href = 'trading.html' if scope == 'cloud' else 'forward_current/index.html'
    evening = status.get('evening') or {}
    if evening and not (all(isinstance(evening.get(k), str) for k in ('session', 'target'))
                        and all(type(evening.get(k)) is int for k in ('frozen', 'expected'))
                        and isinstance(evening.get('accounts'), list)):
        evening = {}
        status = {**status, 'evening': {}, 'summary': {**summary, 'detail': '旧快照缺少分户或目标范围，晚间状态待核'}}
        summary = status['summary']
    timeline = _timeline(status, nodes)
    if evening:
        headline = f'已冻结 {evening["frozen"]}/{evening["expected"]} 户'
        pending = [r for r in evening['accounts'] if not r.get('frozen_at')]
        blockers = '、'.join(str(r['account_id']) for r in pending if r.get('reason') == 'MISSED_CUTOFF' or r.get('missed_at'))
        if blockers and current.get('completed_with_s4_miss') and current.get('target_session') == evening['target']:
            headline = '本轮完成，' + blockers + ' 截止缺单 · ' + headline
        elif blockers:
            headline += ' · ' + blockers + ' 截止缺单'
        elif len(pending) == 1:
            headline += ' · ' + str(pending[0]['account_id']) + ' ' + str(pending[0].get('detail') or '待核')
        evidence = evening.get('delivery_evidence') or {}
        versions = evening.get('delivery_versions')
        delivered = (evening.get('completion_end') and evening.get('delivered_at') and not pending
                     and evening['frozen'] == evening['expected'] == len(evening['accounts']) == 4
                     and isinstance(versions, list) and len(versions) == 4 and versions == evidence.get('delivery_versions')
                     and evidence.get('session') == evening['session'] and evidence.get('target_session') == evening['target']
                     and evening.get('delivery_generation') and evening['delivery_generation'] == evidence.get('generation')
                     and evidence.get('complete') is True and evidence.get('coverage_complete') is True
                     and evidence.get('run_outcome') == 'COMPLETE' and evidence.get('pending_count') == 0)
        if delivered:
            headline = '本期已交付 · ' + headline
        elif evening.get('first_financial_end'):
            headline = '本期已交付，当前制品待复核 · ' + headline
        if running:
            archive_target = current.get('backup_target')
            if current.get('phase') == 'backup_delivery_verification' and archive_target:
                if archive_target < evening['target']:
                    run_label = '正在复验历史归档（' + archive_target + '）'
                elif archive_target == evening['target']:
                    run_label = '正在复验本期恢复点（' + archive_target + '）'
            headline += '｜采样时' + run_label
            if current.get('target_session') and current['target_session'] != evening['target']:
                headline += '（计划日 ' + current['target_session'] + '）'
        context = f'{day_label} · 账务日 {evening["session"]} → 计划日 {evening["target"]}'
        if trading_day and evening['session'] < today and calendar.get('next_business_at'):
            context += f' · 今日 {today} 日终 18:10 到期'
        if (maintenance.get('active') or (status.get('limits') or {}).get('accounts_truncated')
                or summary.get('state') in {'UNKNOWN', 'FAILED', 'INTERRUPTED'}):
            headline = _label(summary) + ' · ' + headline
    else:
        headline, context = _label(summary), calendar_note
    readiness_line = ''
    if evening:
        indicator = status.get('native_current') if 'native_current' in status else evening.get('indicator')
        indicator = indicator or status.get('native_problem') or {}
        verified = {'READY': ('可关机' if indicator.get('shutdown_confirmed') else '交易已就绪，完整交付待核'), 'DAYTIME': '待晚间', 'WAITING': '尚未就绪',
                    'WORKING': '业务处理中', 'BLOCKED': '需要处理', 'UNKNOWN': '关机待核'}
        label = verified.get(indicator.get('state'), '关机待核') if indicator.get('fresh') else '关机待核（缺少有效采样）'
        due = [r for r in evening['accounts'] if r.get('settlement_due') is True]
        known = len(evening['accounts']) == evening['expected'] and all(type(r.get('settlement_due')) is bool for r in evening['accounts'])
        count = str(sum(r.get('settled') is True for r in due)) if known else '待核'
        if not known:
            prior = {r.get('account_id'): r for r in status.get('accounts', [])}
            scoped = next((n for n in (evening.get('nodes') or status.get('nodes', []))
                           if n.get('id') == 'settlement' and n.get('session') == evening['session']), {})
            entries = {r.get('account_id'): r for r in scoped.get('accounts', [])}
            identities = {r.get('account_id') for r in evening['accounts']}
            if (len(identities) == evening['expected'] and identities == set(entries)
                    and all((prior.get(i) or {}).get('simulation_start_session') for i in identities)):
                due = [entries[i] for i in identities if prior[i]['simulation_start_session'] <= evening['session']]
                count, known = str(sum(r.get('state') == 'COMPLETE' for r in due)), True
        required = str(len(due)) if known else '待核'
        readiness_line = f'<p>日结 {count}/{required} 户 · 本机检查 {_text(label)} {_date(indicator.get("observed_at"))}</p>'
        from china_stock_sim.readiness.domain import MESSAGES
        codes = [*(indicator.get('reason_codes') or []), indicator.get('reason')]
        descriptions = {**MESSAGES, 'EXPIRED': '采样已过期', 'WAKE_RECHECK': '唤醒后复核',
                        'CLOCK_OR_RESUME_RECHECK': '时钟变化后复核', 'NATIVE_OWNER_QUERY_TIMEOUT': '进程身份核对超时',
                        'NATIVE_PROCESS_MISMATCH': '原生进程身份已变化', 'NATIVE_OWNER_UNAVAILABLE': '进程身份未获确认',
                        'NATIVE_PROCESS_NOT_LOADED': '原生进程未加载', 'NATIVE_PROGRAM_MISMATCH': '原生程序身份不符',
                        'NATIVE_CURRENT_EVENT_UNAVAILABLE': '缺少原生进程当前观测'}
        if indicator.get('state') == 'UNKNOWN' or not indicator.get('fresh'):
            detail = '；'.join(descriptions[c] for c in dict.fromkeys(codes) if c in descriptions)
            readiness_line += '<p>当前复检：' + _text(detail or '缺少该时刻有效的同范围原生回执') + '</p>'
            if evening.get('previously_delivered_at'):
                readiness_line += '<p>本计划日上次正式交付 ' + _date(evening['previously_delivered_at']) + '</p>'
        first_end = evening.get('first_financial_end') or (evening.get('completion_end') if delivered else None)
        if first_end:
            readiness_line += '<p>本期正式交付 ' + _date(first_end) + '（首次完整交付）</p>'
        if delivered and first_end != evening['completion_end']:
            readiness_line += '<p>当前制品复验 ' + _date(evening['completion_end']) + '</p>'
        if indicator.get('target_session') and indicator['target_session'] != evening['target']:
            readiness_line += f'<p>本机检查对应账务日 {_text(indicator.get("session"))} / 计划日 {_text(indicator["target_session"])}</p>'
        if indicator.get('expires_at'):
            readiness_line += f'<p data-ready-until="{_text(indicator["expires_at"])}"></p>'
    if evening:
        from china_stock_sim.runtime.net_display import timing_text

        metric = evening.get('net_timing')
        readiness_line += '<p>' + _text(timing_text(metric)) + '</p>'
        readiness_line += '<p>净用时扣除程序未运行和网络等待。计划冻结截止 ' + _text(evening.get('target')) + ' 09:00。</p>'
        wall = evening.get('wall_seconds')
        if type(wall) in (int, float):
            readiness_line += f'<p>预置起点至正式交付收尾，墙钟经过 {wall/60:.1f} 分钟。</p>'
    if status.get('trading_diagnostics'):
        from china_stock_sim.reporting.trading_diagnostics import diagnostic_lines

        readiness_line += ''.join('<p>' + _text(line) + '</p>' for line in diagnostic_lines(status['trading_diagnostics']))
    milestone = evening.get('latest_milestone_at') or evening.get('last_progress_at')
    run_times = ''.join(f'<div><dt>{title}</dt><dd>{_date(current.get(key))}</dd></div>'
                        for title, key in [('开始时间', 'started_at'), ('结束时间', 'finished_at')])
    if current.get('run_outcome') or current.get('reason'):
        run_times += '<div><dt>本轮业务结局</dt><dd>' + _text(current.get('run_outcome') or current.get('state')) + ' · ' + _text(current.get('reason')) + '</dd></div>'
        if type(current.get('pending_count')) is int:
            run_times += '<div><dt>本轮余项</dt><dd>' + _text(current['pending_count']) + '</dd></div>'
        for pending in current.get('pending_steps', []):
            run_times += '<div><dt>待办步骤</dt><dd>' + _text(pending.get('step')) + ' · ' + _text(pending.get('reason')) + '</dd></div>'
    if running and current.get('started_at'):
        run_times += (f'<div><dt>本轮已持续</dt><dd data-elapsed-from="{_text(current["started_at"])}">计算中</dd></div>')
    if running and current.get('phase_started_at'):
        run_times += f'<div><dt>当前阶段开始</dt><dd>{_date(current["phase_started_at"])}</dd></div>'
        run_times += (f'<div><dt>当前阶段已持续</dt><dd data-elapsed-from="'
                      f'{_text(current["phase_started_at"])}">计算中</dd></div>')
    services = []
    jobs = [('业务调度', 'workflow', workflow), ('首页刷新', 'homepage', monitor)]
    receipts = status.get('service_receipts') or {}
    if 'uploader' in scheduler:
        jobs.append(('云端上传', 'upload', scheduler['uploader']))
    for title, role, service in jobs:
        runtime = service.get('runtime') or {}
        loaded_text = {True: '已加载', False: '未加载'}.get(service.get('loaded'), '加载状态待确认')
        enabled_text = ('未启用' if service.get('disabled') else
                        {True: '启用', False: '未启用'}.get(service.get('enabled'), '启用状态待确认'))
        last_exit = runtime.get('last_exit_code')
        if service.get('state') == 'CONFIG_DRIFT':
            loaded_text += ' · 安装配置或启动程序与现行版本不符'
        role_receipts = receipts.get(role) or {}
        exit_note = (_previous_workflow_exit(last_exit, role_receipts.get('previous') or {},
                                             role_receipts.get('current'), source_time)
                     if role == 'workflow' else '')
        services.append(f'<div><dt>{title}</dt><dd>{enabled_text} · {loaded_text} · '
            f'{_text(STATE_LABELS.get(runtime.get("state"), "进程待确认"))}'
            f'<br>上一进程退出码：{_text(last_exit if last_exit is not None else "未知")}{exit_note}</dd></div>')
        for key, tag in (('current', '采样时在途调用'), ('previous', '最近已返回或缺结束回执的调用')):
            receipt = (receipts.get(role) or {}).get(key)
            if receipt:
                detail = _text(receipt.get('id')) + ' · 启动 ' + _date(receipt.get('start'))
                if receipt.get('end'):
                    detail += ' · 结束 ' + _date(receipt['end']) + ' · 实际退出码 ' + _text(receipt.get('exit_code'))
                detail += ' · ' + _text(receipt.get('outcome') or receipt.get('state')) + ' ' + _text(receipt.get('reason') or '')
                services.append('<div><dt>' + title + ' · ' + tag + '</dt><dd>' + detail + '</dd></div>')
            elif key == 'previous':
                services.append('<div><dt>' + title + ' · 上一调用</dt><dd>身份与结束回执待核</dd></div>')
    for key, title in (('archive', '运行日志归档'), ('retention', '保护清单及留存')):
        item = receipts.get(key) or {}
        last = item.get('last') or {}
        detail = _text(last.get('state') or '待核') + ' · ' + _text(last.get('reason') or '原因待核')
        detail += ' · 最近办理 ' + _date(last.get('at')) + ' · 最近成功 ' + _date(item.get('last_success_at'))
        detail += ' · 最近新增 ' + _date(item.get('last_progress_at'))
        for field, label in (('cursor_bytes', '检查位置（字节）'), ('nodes_checked', '已查节点'), ('pending_sources', '待查来源')):
            if type(last.get(field)) is int:
                detail += ' · ' + label + ' ' + str(last[field])
        if key == 'retention' and last.get('evidence_change'):
            change = {'MISSING': '所需文件已缺失', 'CHANGED_WHILE_READING': '读取期间文件发生变化',
                      'IDENTITY_CHANGED': '文件与留存计划中的记录不一致'}.get(last['evidence_change'], '文件变化待核')
            detail += ' · 保护核查 ' + change
            if last.get('evidence_path') and scope == 'local':
                detail += ' · ' + _text(last['evidence_path'])
            for field, label in (('expected_size', '原字节'), ('observed_size', '观察字节')):
                if type(last.get(field)) is int:
                    detail += ' · ' + label + ' ' + str(last[field])
        services.append('<div><dt>' + title + '</dt><dd>' + detail + '</dd></div>')
    run_times += ''.join(services)
    publication = cloud_publication or status.get('publication') or {}
    if (scope == 'local' and not publication.get('next_regular_at') and publication.get('scheduled_for')
            and publication.get('schedule') == 'Asia/Shanghai every half hour; catch up the latest due slot only'):
        try:
            slot = datetime.fromisoformat(publication['scheduled_for'])
            if slot.tzinfo is not None and slot.minute in (0, 30) and slot.second == slot.microsecond == 0:
                publication = {**publication, 'next_regular_at': (slot + timedelta(minutes=30)).isoformat(),
                               'outstanding_slot': (publication['scheduled_for'] if publication.get('state') in {'RETRY_WAIT', 'DUE', 'WAITING_WAKE'} else None)}
        except (TypeError, ValueError):
            pass
    if scope == 'cloud':
        publish_label = '每 30 分钟由本机上传'
        publish_detail = '此页面展示最近一次成功上传的快照。关机或离线恢复后，只补最新已到时点一次。'
        publish_time = publication.get('published_at') or publication.get('last_success_at')
        pub_rows = f'<div><dt>成功发布时间</dt><dd>{_date(publish_time)}</dd></div>'
        pub_rows += f'<div><dt>本次发布所属时槽</dt><dd>{_date(publication.get("scheduled_for"))}</dd></div>'
        pub_rows += f'<div><dt>下一次计划同步</dt><dd>{_date(publication.get("next_due_at"))}</dd></div>'
    else:
        configured = publication.get('configured', False)
        publish_label = ('每 30 分钟自动推送' if publication.get('enabled') and configured
                         else '云端尚未启用')
        publish_detail = ('关机或离线恢复后，只补最新已到时点一次；同一时点成功后不重复。' if configured
                          else '等待配置服务器。云端只展示静态页面和必要数据，交易程序仍在本机运行。')
        if publication.get('state') == 'WAITING_WAKE':
            publish_detail += ' 系统仍在睡眠，暂缓上传。唤醒后在下次调度补传最新时槽。'
        pub_rows = (f'<div><dt>最近成功上传所属时槽</dt><dd>{_date(publication.get("last_success_slot"))}</dd></div>'
                    f'<div><dt>成功包记录时刻</dt><dd>{_date(publication.get("last_success_at"))}</dd></div>')
        for title, key in [('上次成功确认时间', 'confirmed_at'), ('已到待补时槽', 'outstanding_slot'), ('失败完成', 'last_failure_at'),
                           ('下次常规调度', 'next_regular_at')]:
            if publication.get(key):
                pub_rows += f'<div><dt>{title}</dt><dd>{_date(publication[key])}</dd></div>'
    if scope == 'cloud':
        prior = status.get('publication') or {}
        if prior.get('last_error'):
            pub_rows += '<div><dt>打包时本机上次上传失败</dt><dd>' + _date(prior.get('last_failure_at')) + '</dd></div>'
            pub_rows += _transfer_failure(prior.get('failure_tool'))
            if prior.get('next_retry_at'):
                pub_rows += '<div><dt>该失败回执的最早重试</dt><dd>' + _date(prior['next_retry_at']) + '</dd></div>'
    if publication.get('last_error'):
        publish_detail += ' 最近一次同步未成功，保留上一份完整页面，等待重试。'
        pub_rows += _transfer_failure(publication.get('failure_tool'))
        if publication.get('failure_slot'):
            pub_rows += '<div><dt>失败对应时槽</dt><dd>' + _date(publication['failure_slot']) + '</dd></div>'
        if publication.get('next_retry_at'):
            pub_rows += '<div><dt>最早重试时间</dt><dd>' + _date(publication['next_retry_at']) + '</dd></div>'
    delivered = publication.get('trading_revisions') or {}
    if isinstance(delivered, dict) and (publication.get('configured') or publication.get('last_success_at') or publication.get('published_at')):
        behind = []
        comparisons = []
        for account in status.get('accounts', []):
            identity, local = account.get('account_id'), account.get('last_rendered_revision')
            remote = delivered.get(identity)
            required = account.get('report_revision')
            versions = [str(n) if type(n) is int else '待核' for n in (required, local, remote)]
            comparisons.append(f'{identity} · 应交 {versions[0]} · 本机交易页 {versions[1]} · 云端包 {versions[2]}')
            if type(required) is int and type(local) is int and required > local:
                behind.append(f'{identity}（应交 {required}，本机 {local}，云端 {remote if type(remote) is int else "待核"}）')
            elif type(local) is int and local > 0 and remote is None:
                behind.append(f'{identity}（本机 {local}，云端修订待核）')
            elif type(local) is int and type(remote) is int and local > remote:
                behind.append(f'{identity}（本机 {local}，云端 {remote}）')
        if comparisons:
            pub_rows += '<div><dt>交易页报告修订 · 本机采样与云端包</dt><dd>' + '<br>'.join(map(_text, comparisons)) + '</dd></div>'
        if delivered:
            pub_rows += '<div><dt>已上传交易页修订</dt><dd>' + _text('、'.join(
                f'{a} r{v}' for a, v in sorted(delivered.items()) if type(v) is int)) + '</dd></div>'
        if behind:
            pub_rows += '<div><dt>待同步的交易页修订</dt><dd>' + _text('、'.join(behind)) + '</dd></div>'
    freshness = {
        'scope': scope, 'sampled_at': source_time,
        'stale_after_seconds': (status.get('freshness') or {}).get('local_stale_after_seconds', 1800),
        'next_due_at': publication.get('next_due_at'),
        'published_at': publication.get('published_at') or publication.get('last_success_at'),
    }
    payload = json.dumps({'status': status, 'freshness': freshness}, ensure_ascii=False, separators=(',', ':'))
    payload = (payload.replace('&', '\\u0026').replace('<', '\\u003c').replace('>', '\\u003e')
               .replace('\u2028', '\\u2028').replace('\u2029', '\\u2029'))
    if len(payload.encode()) > 500_000:
        raise ValueError('首页状态数据超出展示上限')
    mode_label = '云端只读快照' if scope == 'cloud' else '本机运行状态'
    refresh_label = ('云端每 30 分钟同步' if scope == 'cloud'
                     else '本机每 2 分钟采样 · ' + monitor_label)
    return f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="60"><meta name="color-scheme" content="light">
<title>运行总览 · A股前向模拟</title><style>
*{{box-sizing:border-box}}
:root{{font:14px/1.55 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;color:#213345;background:#f4f6f8}}
body{{margin:0}}.wrap{{max-width:1050px;margin:auto;padding:24px 28px}}header,.actions,footer{{display:flex;align-items:center;justify-content:space-between;gap:12px}}
header{{margin-bottom:18px}}.brand,.subtitle,.eyebrow,footer,.timing{{color:#52677c;font-size:12px}}.brand{{letter-spacing:1.6px;font-size:10px}}h1{{font-size:25px;margin:2px 0}}.subtitle,.panel-head p{{margin:0}}.actions a{{color:#214d76;text-decoration:none;padding:8px 12px;border:1px solid #cdd9e3;border-radius:8px;background:white}}.actions .primary{{background:#235681;color:white}}
.panel{{background:white;border:1px solid #d7e1e8;border-radius:14px;overflow:hidden}}.panel-head{{padding:17px 22px;background:#edf4f8}}.panel-head h2{{font-size:23px;margin:3px 0}}.panel-head p{{font-size:12px;color:#52677c}}
.nodes{{list-style:none;margin:0;padding:0 22px}}.node{{border-top:1px solid #e3e9ef}}.node:first-child{{border:0}}.node>details>summary{{display:grid;grid-template-columns:minmax(13em,1fr) minmax(12em,1.4fr) auto 1em;align-items:center;gap:12px;list-style:none;padding:13px 0}}.node>details>summary::-webkit-details-marker{{display:none}}summary{{cursor:pointer}}summary:hover .stage-title{{color:#175d94}}.stage-title{{font-weight:650}}.stage-brief{{font-size:12px;color:#4d6478;overflow-wrap:anywhere}}.chevron{{color:#647c90}}.node>details[open]>summary .chevron{{transform:rotate(180deg)}}
.badge{{display:inline-block;padding:3px 8px;border-radius:6px;font-size:11px;color:#516575;background:#eef2f5;white-space:nowrap}}.success{{color:#206345;background:#e6f3ea}}.active{{color:#164e88;background:#e5f0fe}}.warning{{color:#805609;background:#fff0d4}}.error{{color:#97303b;background:#fce6e8}}.stage-body{{padding:0 14px 14px;border-left:2px solid #c7d9e6;margin:0 0 12px 3px}}.stage-body p,.operations p{{font-size:12px;margin:3px 0;color:#52677c;overflow-wrap:anywhere}}.stage-body h4{{font-size:13px;margin:12px 0 4px}}.account-row{{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;padding:8px 0;border-top:1px solid #edf1f4}}.account-row>div{{min-width:0}}.account-row strong{{font-size:12px;overflow-wrap:anywhere}}.account-row details{{font-size:12px;color:#45617a;margin-top:6px}}.operations{{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:14px 0}}.operations>details{{align-self:start;border:1px solid #d7e1e8;border-radius:9px;padding:9px 12px;background:white;font-size:12px}}dl{{margin:6px 0}}dl>div{{display:flex;gap:12px;padding:4px 0}}dt{{color:#607589}}dd{{margin:0;overflow-wrap:anywhere}}footer{{font-size:11px}}.notice{{padding:10px 14px;margin-bottom:12px;color:#79580b;background:#fff3d8;border-radius:8px}}a:focus-visible,summary:focus-visible{{outline:3px solid #5189b6;outline-offset:1px}}time{{font-variant-numeric:tabular-nums}}
@media(max-width:560px){{.wrap{{padding:16px 12px}}.brand{{display:none}}h1{{font-size:20px}}.actions{{flex-direction:column;gap:4px}}.actions a{{font-size:12px;padding:4px 8px}}.nodes{{padding:0 12px}}.panel-head{{padding:13px}}.panel-head h2{{font-size:19px}}.node>details>summary{{grid-template-columns:minmax(0,1fr) auto 12px;gap:3px 6px;padding:10px 0}}.stage-title{{grid-column:1;grid-row:1}}.stage-brief{{grid-column:1/4;grid-row:2}}.node summary>.badge{{grid-column:2;grid-row:1}}.chevron{{grid-column:3;grid-row:1}}.operations{{grid-template-columns:1fr;gap:6px}}footer{{flex-wrap:wrap}}}}
</style></head><body><div class="wrap">
<header><div><div class="brand">SIMULATE CHINA STOCKS</div><h1>运行总览</h1><p class="subtitle">现在 · 北京时间 <span id="live-clock"></span><br>{mode_label} · 业务采样 {_date(source_time)}{(" · 发布 " + _date(freshness["published_at"])) if scope == "cloud" else ""}</p></div><nav class="actions" aria-label="看板导航"><a class="button primary" id="trading-link" href="{trade_href}">交易看板 ↗</a><a class="button" href="index.html">刷新页面</a></nav></header>
<div id="stale-notice" class="notice" role="status" hidden></div>
<main><section class="panel flow" aria-label="每日运行流程"><div class="panel-head"><p class="eyebrow">{'晚间运行流程' if evening else '每日运行流程'} · {_text(context)}</p><h2 id="summary-label">{_text(headline)}</h2>{readiness_line}<p>{'最近规划或备份进展 ' + _date(milestone) if milestone else _text(summary.get('detail'))}</p></div>
<ol class="nodes">{timeline}</ol></section>
<section class="operations" aria-label="运行与发布"><details data-section="service"><summary>{'采样时运行' if running and scope == 'cloud' else '后台与调度'} · {_text(run_label)}</summary><p>{_text(schedule_label)} · {_text(schedule_note)} · {_text(monitor_label)}</p><p>{_text(current.get('detail'))}</p><dl><div><dt>本轮账务日 / 计划日</dt><dd>{_text(current.get('session') or '—')} / {_text(current.get('target_session') or '—')}</dd></div>{run_times}<div><dt>下次业务检查</dt><dd>{_date(calendar.get('next_check_at'))}</dd></div></dl></details>
<details data-section="publication"><summary>{'云端快照' if scope == 'cloud' else '云端同步'} · {'最近同步失败' if publication.get('last_error') else _text(publish_label)}</summary><p>{publish_detail}</p><dl>{pub_rows}</dl></details></section></main>
<footer><span>{refresh_label}</span><span>只读展示 · 刷新页面不触发交易或模型调用</span></footer>
</div><script type="application/json" id="run-home-data">{payload}</script><script>
(()=>{{'use strict';const data=JSON.parse(document.getElementById('run-home-data').textContent),fresh=data.freshness;
const fmt=new Intl.DateTimeFormat('zh-CN',{{timeZone:'Asia/Shanghai',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false}});
document.querySelectorAll('time[data-iso]').forEach(el=>{{const d=new Date(el.dataset.iso);if(!Number.isNaN(d.getTime())){{el.textContent=fmt.format(d);el.dateTime=el.dataset.iso;el.title=el.dataset.iso}}}});
const storageKey='run-home-view:'+location.pathname+':'+(data.status.evening?.target||data.status.today);try{{const saved=JSON.parse(sessionStorage.getItem(storageKey)||'null');if(saved){{document.querySelectorAll('details[data-section]').forEach(d=>{{d.open=(saved.open||[]).includes(d.dataset.section)}});requestAnimationFrame(()=>window.scrollTo(0,saved.scroll||0))}}}}catch(_){{}}
window.addEventListener('beforeunload',()=>{{try{{sessionStorage.setItem(storageKey,JSON.stringify({{scroll:window.scrollY,open:Array.from(document.querySelectorAll('details[open]')).map(d=>d.dataset.section)}}))}}catch(_){{}}}});
function tick(){{const now=Date.now(),measureTime=Date.parse(fresh.sampled_at);document.getElementById('live-clock').textContent=new Intl.DateTimeFormat('zh-CN',{{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false}}).format(now);
document.querySelectorAll('[data-elapsed-from]').forEach(el=>{{const start=Date.parse(el.dataset.elapsedFrom);if(Number.isFinite(start)&&Number.isFinite(measureTime)){{const n=Math.max(0,Math.floor((measureTime-start)/1000));el.textContent=Math.floor(n/3600)+'小时 '+Math.floor(n%3600/60)+'分 '+n%60+'秒'}}}});
const sampled=Date.parse(fresh.sampled_at),deadline=Date.parse(fresh.next_due_at),published=Date.parse(fresh.published_at);const uncertain=!Number.isFinite(sampled)||sampled>now+300000||(Number.isFinite(published)&&published>now+300000)||(fresh.scope==='cloud'&&!Number.isFinite(deadline));const stale=fresh.scope==='cloud'?(Number.isFinite(deadline)&&now>=deadline):(Number.isFinite(sampled)&&now-sampled>fresh.stale_after_seconds*1000);const notice=document.getElementById('stale-notice');
if(uncertain){{notice.hidden=false;notice.textContent='采样或发布时间无法确认，请检查来源记录和本机时钟。';if(!data.status.evening?.target)document.getElementById('summary-label').textContent='状态时点待确认'}}else if(stale){{notice.hidden=false;notice.textContent=fresh.scope==='cloud'?'下一次计划同步时间已到，新的发布尚未到达。以下仍是上一次成功上传的快照，等待本机补传。':'状态已超过30分钟未更新。以下为上次采样结果，请以新的后台记录为准。';if(!data.status.evening?.target)document.getElementById('summary-label').textContent=fresh.scope==='cloud'?'云端等待下一次更新':'状态更新滞后'}}
document.querySelectorAll('[data-ready-until]').forEach(el=>{{if(now>=Date.parse(el.dataset.readyUntil))el.textContent='以上本机检查现已过期，请以新的本机采样为准。'}});
document.querySelectorAll('.node[data-planned-at]').forEach(el=>{{const badge=el.querySelector('.badge');if(badge&&badge.dataset.state==='SCHEDULED'&&Number.isFinite(Date.parse(el.dataset.plannedAt))&&now>=Date.parse(el.dataset.plannedAt)){{badge.textContent='待后台确认'}}}});
}}window.addEventListener('pageshow',tick);document.addEventListener('visibilitychange',tick);tick();setInterval(tick,1000);}})();
</script></body></html>'''
