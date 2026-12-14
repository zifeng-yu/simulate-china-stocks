import json
from datetime import datetime

import pytest

from china_stock_sim.runtime import net_display

NOW = datetime.fromisoformat('2026-12-03T20:00:00+08:00')
DAY, TARGET = '2026-12-03', '2026-12-04'


def metric(low, high, *, delivered=False, verdict=None):
    return {'state': 'EXACT' if low == high else 'BOUNDED', 'budget_seconds': 5400,
            'lower_seconds': low, 'upper_seconds': high, 'net_seconds': low if low == high else None,
            'delivery_complete': delivered, 'within_time_budget': verdict,
            'measurement_scope': 'workflow_net_runtime'}


@pytest.mark.parametrize(('value', 'expected'), [
    (None, '缺本目标计时证据'),
    ({**metric(30, 30, delivered=True, verdict=True), 'net_seconds': 6000}, '缺本目标计时证据'),
    ({'wall_seconds': 1800, 'within_90_minutes': True}, '缺本目标计时证据'),
    (metric(200, 200), '交付尚未证实'),
    (metric(200, 200, delivered=True, verdict=True), '达到90分钟争取目标'),
    (metric(5400, 5400, delivered=True, verdict=True), '达到90分钟争取目标'),
    (metric(5401, 5401, verdict=False), '超过90分钟争取目标'),
    (metric(5300, 5500, delivered=True), '90分钟争取目标待核'),
    (metric(5300, 5500, delivered=True, verdict=True), '90分钟争取目标待核'),
    (metric(5300, 5350, delivered=True, verdict=True), '达到90分钟争取目标'),
])
def test_local_runtime_budget_and_delivery_remain_independent(value, expected):
    assert expected in net_display.timing_text(value)


@pytest.mark.parametrize(('value', 'accepted', 'stretch', 'delivered'), [
    (metric(5400, 5400, delivered=True, verdict=True), '在150分钟可接受线内', '达到90分钟争取目标', True),
    (metric(5400.000001, 5400.000001, delivered=True, verdict=False), '在150分钟可接受线内', '超过90分钟争取目标', True),
    (metric(9000, 9000, delivered=True, verdict=False), '在150分钟可接受线内', '超过90分钟争取目标', True),
    (metric(9000.000001, 9000.000001, delivered=True, verdict=False), '超过150分钟可接受线', '超过90分钟争取目标', True),
    (metric(5300, 9000, delivered=True), '在150分钟可接受线内', '90分钟争取目标待核', True),
    (metric(5500, 9010, delivered=True, verdict=False), '150分钟可接受线待核', '超过90分钟争取目标', True),
    (metric(5399, 9001, delivered=True), '150分钟可接受线待核', '90分钟争取目标待核', True),
    (metric(5400, 5400), '150分钟可接受线待定', '90分钟争取目标待定', False),
    (metric(5500, 9000, verdict=False), '150分钟可接受线待定', '超过90分钟争取目标', False),
    (metric(9000, 9200, verdict=False), '150分钟可接受线待定', '超过90分钟争取目标', False),
    (metric(9001, 9500, verdict=False), '超过150分钟可接受线', '超过90分钟争取目标', False),
])
def test_delivery_and_both_limits_use_unrounded_net_bounds(value, accepted, stretch, delivered):
    text = net_display.timing_text(value)
    assert accepted in text and stretch in text
    assert ('已交付' in text) is delivered
    assert ('交付尚未证实' in text) is not delivered
    assert '失败' not in text
    if value['lower_seconds'] in (5400.000001, 9000.000001):
        assert '略高于' in text


def test_unavailable_runtime_never_grants_either_time_goal():
    value = {**metric(0, 500, delivered=True), 'state': 'UNAVAILABLE'}
    text = net_display.timing_text(value)
    assert '已交付' in text and '均待核' in text and '达到' not in text
    assert '已交付' not in net_display.timing_text({'wall_seconds': 100, 'delivery_complete': True})
    wall = {**metric(30, 30, delivered=True, verdict=True), 'measurement_scope': 'wall_clock'}
    assert '均待核' in net_display.timing_text(wall)


def test_closed_scope_must_match_target_and_be_fresh(tmp_path, monkeypatch):
    known = metric(200, 200, delivered=True, verdict=True)
    incomplete = metric(50, 50)
    monkeypatch.setattr(net_display, 'read_target_net', lambda *args, **kwargs: incomplete)
    path = tmp_path / 'reports/dashboard-snapshots/native-delivery-context.json'
    path.parent.mkdir(parents=True)
    row = {'session': DAY, 'target_session': TARGET, 'sampled_at': NOW.isoformat(),
           'net_timing': known, 'coverage_complete': True, 'complete': True}
    path.write_text(json.dumps(row))
    assert net_display.target_timing(tmp_path, DAY, TARGET, NOW) == known
    for changes in ({'target_session': DAY}, {'coverage_complete': False},
                    {'complete': False}, {'sampled_at': DAY + 'T19:50:00+08:00'}):
        path.write_text(json.dumps({**row, **changes}))
        assert net_display.target_timing(tmp_path, DAY, TARGET, NOW) == incomplete
    path.write_bytes(b'{' + b'x' * 32769)
    assert net_display.target_timing(tmp_path, DAY, TARGET, NOW) == incomplete


def test_publication_transfer_reports_confirmed_safe_cause_or_missing_evidence():
    from china_stock_sim.reporting.run_home import (
        _REMOTE_CHECKS,
        _TRANSPORT_REASONS,
        _transfer_failure,
    )
    TOOL_REASONS = pytest.importorskip("china_stock_sim.publishing.state").TOOL_REASONS

    assert _TRANSPORT_REASONS.keys() == TOOL_REASONS
    assert _REMOTE_CHECKS.keys() == pytest.importorskip("china_stock_sim.publishing.state").REMOTE_CHECKS
    row = {'tool': 'SSH', 'operation': 'VERIFY_CURRENT', 'last_confirmed_step': 'INSPECT',
           'tool_exit_code': 255, 'error_code': 'COMMAND_FAILED'}
    assert '当前回执未记录可核细因' in _transfer_failure(row)
    assert '域名解析失败' in _transfer_failure({**row, 'reason': 'DNS_LOOKUP_FAILED'})
    assert '核对现行版本 · 最近已核步骤 检查远端' in _transfer_failure(row)
    assert '远端核对位置 现行清单' in _transfer_failure({**row, 'remote_check':'CURRENT_MANIFEST'})
    assert '命令退出码 255' in _transfer_failure(row)
    assert 'HOST@SECRET' not in _transfer_failure({**row, 'reason': 'HOST@SECRET'})
    assert '细因待核' in _transfer_failure(None)


@pytest.mark.parametrize(('model_state', 'limit', 'home_state', 'text'), [
    ('MODEL_FAILED', 2, 'FAILED', '模型规划失败，尚未冻结（已用 2/2 次）'),
    ('RETRY_AUTHORIZED', 10, 'PENDING', '已授权模型续办，尚未冻结（已用 2/10 次）'),
    ('PREPARED', 10, 'PENDING', '模型决策已准备，尚未冻结（已用 2/10 次）'),
    ('MODEL_EVIDENCE_UNKNOWN', None, 'UNKNOWN', '模型续办或尝试记录待核'),
])
def test_three_surfaces_render_one_model_fact_and_respect_cutoff(model_state, limit, home_state, text):
    from types import SimpleNamespace

    from china_stock_sim.readiness.domain import evaluate
    from china_stock_sim.reporting.trading_ui import planning_notice, target_label
    from china_stock_sim.scheduler.status import _plan

    model = {'state': model_state, 'attempts_used': 2, 'total_attempt_limit': limit}
    plan = {'state': model_state, 'target': TARGET, 'model_planning': model}
    audit = {'plans': [], 'no_plan_records': []}
    assert target_label(audit, {}, plan) == text
    assert text in planning_notice({}, audit, TARGET, [], plan)
    cutoff = {'status': 'MISSED_CUTOFF', 'target_session': TARGET}
    assert target_label({**audit, 'no_plan_records':[cutoff]}, {}, plan) == '已登记截止缺单'
    assert text not in planning_notice({}, {**audit, 'no_plan_records':[cutoff]}, TARGET, [], plan)
    account = {'account_id':'LLM', 'strategy_id':'LLM-Daily', 'state':'READY', 'simulation_start_session':DAY,
               'sessions':{TARGET:{'model_planning':model}}}
    settings = SimpleNamespace(raw={'strategies':{'llm':{'enabled':True}}})
    running = _plan(account, TARGET, DAY, [], NOW, settings)
    assert (running['state'], running['detail']) == (home_state, text)
    assert _plan(account, TARGET, DAY, [], datetime.fromisoformat(TARGET+'T09:00:00+08:00'), settings)['state'] == 'MISSED'
    facts = {'accounts':[{**account,'model_planning':model,'reasons':['NEXT_PLAN_PENDING']}]}
    native = evaluate(facts, NOW, {'business_session':DAY,'target_session':TARGET,'daytime':False})
    assert not native['accounts'][0]['ready'] and text in native['accounts'][0]['summary']


def test_frozen_empty_plan_precedes_older_model_failure():
    from china_stock_sim.reporting.trading_ui import target_label
    audit = {'plans':[{'target_session':TARGET, 'status':'EMPTY'}], 'no_plan_records':[]}
    planning = {'target':TARGET, 'state':'MODEL_FAILED', 'model_planning':{'state':'MODEL_FAILED'}}
    assert target_label(audit, {}, planning) == '已冻结合法空计划'
