"""Independent date/process/evidence acceptance for the lightweight run homepage."""

import json
import sqlite3
from copy import deepcopy
from datetime import datetime, timedelta
from importlib.util import find_spec

import pytest
from file_snapshots import file_hashes

from china_stock_sim.ledger.monitoring import read_runtime_facts
from china_stock_sim.ledger.store import initialize
from china_stock_sim.reporting.run_home import render_home
from china_stock_sim.scheduler.state import WorkflowJournal
from china_stock_sim.scheduler.status import build_status
from china_stock_sim.scheduler.workspace import writer_lock

TODAY = '2026-11-02'
PREVIOUS = '2026-10-30'
NEXT = '2026-11-03'
CALENDAR = [{'date': day, 'is_trading_day': flag} for day, flag in (
    ('2026-10-29', '1'), ('2026-10-30', '1'), ('2026-10-31', '0'),
    ('2026-11-01', '0'), ('2026-11-02', '1'), ('2026-11-03', '1'),
    ('2026-11-04', '1'), ('2026-11-05', '1'), ('2026-11-06', '1'))]


@pytest.fixture
def home_settings(settings):
    for key in ('market', 'execution', 'schedule'):
        settings.raw[key]['enabled'] = True
    for row in settings.raw['strategies'].values():
        row['enabled'] = True
    return settings


def account_facts(*, start=TODAY, frozen=True):
    accounts = []
    for identity, strategy in [('S1', 'S1'), ('S1-LT', 'S1-LT'), ('LLM', 'LLM-Daily')]:
        rows = {day: {'display_name': identity, 'plan': None, 'statement': None,
                      'order_count': 0, 'pending_order_count': 0, 'no_plan_reason': None}
                for day in (PREVIOUS, TODAY, NEXT)}
        if frozen:
            rows[TODAY]['plan'] = {'plan_id': 'plan:' + identity, 'target_session': TODAY,
                'status': 'FROZEN', 'frozen_at': '2026-11-01T21:00:00+08:00', 'order_count': 2}
        accounts.append({'account_id': identity, 'strategy_id': strategy, 'state': 'READY',
            'simulation_start_session': start, 'account_revision': 2, 'report_revision': 4,
            'last_rendered_revision': 4, 'settled_through': None, 'valued_through': None,
            'restate_from': None, 'sessions': rows})
    return {'state': 'READY', 'accounts': accounts, 'accounts_truncated': False, 'issues': []}


def add_strategy_four(facts, identity='S4', **fields):
    account = deepcopy(facts['accounts'][0])
    account.update(account_id=identity, strategy_id='S4', **fields)
    facts['accounts'].append(account)
    return account


def journal_at(now, phases=(), *, state='RUNNING', session=TODAY, target=NEXT, birth='born-1'):
    now = datetime.fromisoformat(now)
    entries = []
    for index, value in enumerate(phases):
        entries.append({'phase': value['phase'], 'session': session, 'target_session': target,
            'account_id': None, 'recorded_at': (now - timedelta(seconds=60-index)).isoformat(),
            'result': {}, **value})
    attempt = {'state': state, 'attempt': 1, 'pid': 123,
               'started_at': (now - timedelta(seconds=120)).isoformat(),
               'finished_at': None if state == 'RUNNING' else (now - timedelta(seconds=1)).isoformat(),
               'metadata': {'business_session': session, 'target_session': target, 'process_birth': birth},
               'result': {'session': session, 'target_session': target}, 'phases': entries, 'steps': []}
    return {'schema_version': 1, 'state': state, 'current': 'run-1',
            'runs': {'run-1': {'run_id': 'run-1', 'state': state, 'attempts': [attempt]}}, 'tasks': {}}


def project_status(settings, *, now='2026-11-02T10:00:00+08:00', facts=None, journal=None,
                   calendar=None, process_probe=None):
    return build_status(settings, now=datetime.fromisoformat(now),
        ledger_facts=account_facts() if facts is None else facts,
        journal={'schema_version': 1, 'state': 'NOT_STARTED', 'runs': {}, 'tasks': {}}
        if journal is None else journal,
        calendar=deepcopy(CALENDAR) if calendar is None else calendar,
        process_probe=process_probe or (lambda pid: {'state': 'ALIVE', 'birth': 'born-1'}),
        scheduler_info={'workflow': {'state': 'INSTALLED', 'enabled': True, 'installed': True,
            'loaded': True, 'file_matches': True}, 'monitor': {'state': 'NOT_INSTALLED'}})


def nodes(result):
    return {row['id']: row for row in result['nodes']}


@pytest.mark.parametrize(('at', 'plan_status', 'phase_state', 'expected'), [
    ('10:00:00', None, 'COMPLETE', 'SCHEDULED'),
    ('19:30:00', None, 'SKIPPED', 'WAITING_UPSTREAM'),
    ('19:30:00', None, 'COMPLETE', 'UNKNOWN'),
    ('19:30:00', 'FROZEN', 'COMPLETE', 'COMPLETE'),
    ('19:30:00', 'EMPTY', 'COMPLETE', 'COMPLETE'),
])
def test_next_plan_shows_enabled_s4_for_its_target(home_settings, at, plan_status, phase_state, expected):
    home_settings.raw['strategy_four'] = {'enabled': True, 'account_id': 'S4'}
    facts = account_facts()
    account = add_strategy_four(facts)
    account['sessions'][TODAY]['display_name'] = '策略四'
    account['sessions'][NEXT]['display_name'] = '策略四'
    if plan_status:
        account['sessions'][NEXT]['plan'] = {
            'plan_id': 'plan:S4', 'target_session': NEXT, 'status': plan_status,
            'frozen_at': TODAY + 'T19:00:00+08:00', 'order_count': int(plan_status == 'FROZEN'),
        }
    now = TODAY + 'T' + at + '+08:00'
    journal = journal_at(now, [{'phase': 'strategy_four', 'state': phase_state,
        'account_id': 'S4', 'result': {
            'state': phase_state,
            'reason': 'S4_PRIMARY_WORK_PENDING' if phase_state == 'SKIPPED' else None,
        }}], state='COMPLETE')
    result = project_status(home_settings, now=now, facts=facts, journal=journal)
    next_plan = nodes(result)['next_plan']
    assert [row['account_id'] for row in next_plan['accounts']] == ['S1', 'S1-LT', 'LLM', 'S4']
    s4 = next_plan['accounts'][-1]
    assert (s4['target_session'], s4['state']) == (NEXT, expected)
    if plan_status == 'EMPTY':
        assert (s4['detail'], s4['order_count']) == ('已冻结合法空计划', 0)
    html = render_home(result)
    section = html.split('data-section="next_plan"', 1)[1].split('</details>', 1)[0]
    assert '4 个账户' in section and '<strong>策略四</strong>' in section
    for name in ('morning_plan', 'input_review', 'settlement', 'report_daily', 'report_plan'):
        assert [row['account_id'] for row in nodes(result)[name]['accounts']] == ['S1', 'S1-LT', 'LLM', 'S4']
    assert {row['account_id'] for row in result['accounts']} == {'S1', 'S1-LT', 'LLM', 'S4'}

    home_settings.raw['strategy_four']['enabled'] = False
    disabled = project_status(home_settings, now=now, facts=facts, journal=journal)
    assert len(nodes(disabled)['next_plan']['accounts']) == 3
    assert 'strategy_four' not in disabled
    assert len(disabled['accounts']) == 4  # Disabling the stage leaves the registered account visible.


@pytest.mark.parametrize(('start', 'review', 'valuation', 'plan', 'synced', 'expected'), [
    (NEXT, False, None, None, True, ('NOT_REQUIRED', 'NOT_REQUIRED', 'NOT_REQUIRED', 'WAITING_UPSTREAM')),
    (TODAY, False, None, None, True, ('WAITING_UPSTREAM', 'WAITING_UPSTREAM', 'WAITING_UPSTREAM', 'WAITING_UPSTREAM')),
    (TODAY, True, 'PROVISIONAL', 'EMPTY', False, ('COMPLETE', 'WAITING_DATA', 'WAITING_UPSTREAM', 'WAITING_UPSTREAM')),
    (TODAY, True, 'PROVISIONAL', 'EMPTY', True, ('COMPLETE', 'WAITING_DATA', 'COMPLETE', 'COMPLETE')),
    (TODAY, True, 'FINAL', 'FROZEN', True, ('COMPLETE', 'COMPLETE', 'COMPLETE', 'COMPLETE')),
])
def test_s4_nodes_require_own_review_and_report_evidence(
    home_settings, start, review, valuation, plan, synced, expected,
):
    home_settings.raw['strategy_four'] = {'enabled': True, 'account_id': 'S4'}
    facts = account_facts()
    account = add_strategy_four(facts, simulation_start_session=start, last_rendered_revision=4 if synced else 3)
    if valuation:
        account['sessions'][TODAY]['statement'] = {
            'processed_at': TODAY + 'T19:05:00+08:00', 'valuation_status': valuation,
            'accounting_status': 'COMPLETE' if valuation == 'FINAL' else 'PARTIAL',
        }
        if valuation == 'FINAL':
            account.update(settled_through=TODAY, valued_through=TODAY)
    if plan:
        account['sessions'][NEXT]['plan'] = {
            'target_session': NEXT, 'status': plan, 'frozen_at': TODAY + 'T19:10:00+08:00',
        }
    now = TODAY + 'T20:00:00+08:00'
    phases = [{'phase': 'input_review', 'state': 'COMPLETE', 'account_id': a}
              for a in ('LLM', None)]
    if review:
        phases.append({'phase': 'input_review', 'state': 'COMPLETE', 'account_id': 'S4'})
    phases.extend({'phase': name, 'state': 'COMPLETE'} for name in ('report_daily', 'report_plan'))
    result = project_status(home_settings, now=now, facts=facts,
                            journal=journal_at(now, phases, state='COMPLETE'))
    current = nodes(result)
    names = ('input_review', 'settlement', 'report_daily', 'report_plan')
    views = [current[name]['accounts'][-1] for name in names]
    assert tuple(row['state'] for row in views) == expected
    assert all(row['account_id'] == 'S4' for row in views)
    assert len(views[1]['phases']) == 4
    if synced and valuation:
        assert ('暂估账单' if valuation == 'PROVISIONAL' else '最终日结') in views[2]['detail']
    if start == NEXT:
        assert current['morning_plan']['accounts'][-1]['state'] == 'NOT_REQUIRED'


@pytest.mark.parametrize(('hour', 'session', 'target'), [('10:00', PREVIOUS, TODAY), ('20:00', TODAY, NEXT)])
def test_evening_timeline_keeps_one_cycle_and_embeds_s4_in_freeze(home_settings, hour, session, target):
    home_settings.raw['strategy_four'] = {'enabled': True, 'account_id': 'S4'}
    facts = account_facts(start=PREVIOUS)
    add_strategy_four(facts)
    value = project_status(home_settings, now=f'{TODAY}T{hour}:00+08:00', facts=facts)
    evening = value['evening']
    assert (evening['session'], evening['target']) == (session, target)
    cycle = {n['id']: n for n in evening['nodes']}
    assert cycle['morning_plan']['target_session'] == session
    assert (cycle['next_plan']['session'], cycle['next_plan']['target_session']) == (session, target)
    for scope in ('local', 'cloud'):
        markup = render_home(value, scope=scope).split('<script', 1)[0]
        assert '<aside' not in markup and markup.count('class="nodes"') == 1
        assert markup.count('<li class="node"') == 8
        assert markup.index('data-node="next_plan"') < markup.index('data-node="report_plan"')
        assert '<details open' not in markup
        plan = markup.split('data-section="next_plan"', 1)[1].split('</li>', 1)[0]
        assert '4 个账户' in plan and f'目标日 {target}' in plan
        assert plan.count('class="account-row"') == 4


def test_evening_records_1810_and_preserves_historical_due_time(home_settings):
    home_settings.raw['strategy_four'] = {'enabled': True, 'account_id': 'S4'}
    facts = account_facts(start=PREVIOUS)
    add_strategy_four(facts)
    journal = WorkflowJournal(home_settings)
    at = TODAY + 'T18:10:00+08:00'
    journal.start('first', now=at)
    journal.context('first', now=at, business_session=TODAY, target_session=NEXT)
    raw = journal.read()
    saved = raw['evenings'][NEXT]
    assert saved['due_at'] == saved['started_at'] == at
    def evening():
        return project_status(home_settings, facts=facts, journal=raw, now=TODAY + 'T20:00:00+08:00')['evening']
    assert evening()['wake_delay_minutes'] == 0
    saved.pop('due_at')
    saved['started_at'] = TODAY + 'T19:15:00+08:00'
    assert evening()['due_at'] == TODAY + 'T19:00:00+08:00'
    assert evening()['wake_delay_minutes'] == 15


def test_s4_disclosure_wait_reaches_home_for_its_account_and_target(home_settings):
    home_settings.raw['strategy_four'] = {'enabled': True, 'account_id': 'S4'}
    facts = account_facts()
    account = add_strategy_four(facts)
    now = TODAY + 'T20:00:00+08:00'
    gap = {'market': 'SZ', 'date': TODAY}
    doc = ['SZ000520', 'cn:1225680913']
    progress = {'state': 'WAITING_INPUT', 'reason': 'DISCOVERY_COVERAGE_PENDING',
                'collection_state': 'PARTIAL', 'remaining_batches': 0,
                'missing_windows': [gap, {'market': 'SZ', 'date': 'invalid'}],
                'missing_documents': [doc, ['SZ000520', 'untrusted-field']],
                'wake_condition': 'NEW_WINDOW_PROOF_OR_TARGET_CUTOFF'}
    phase = {'phase': 'strategy_four', 'account_id': 'S4', 'state': 'WAITING', 'result': progress}
    for changes, visible in [({}, True), ({'account_id': None}, False),
                             ({'target_session': TODAY}, False), ({'state': 'FAILED'}, False)]:
        journal = journal_at(now, [{**phase, **changes}], state='COMPLETE')
        projected = project_status(home_settings, now=now, facts=facts, journal=journal)
        row = projected['strategy_four']
        assert row == nodes(projected)['next_plan']['accounts'][-1]
        if visible:
            assert row['missing_windows'] == [gap] and row['missing_documents'] == [doc]
            assert row['remaining_batches'] == 0 and row['collection_state'] == 'PARTIAL'
        else:
            assert 'wake_condition' not in row
        for scope in ('local', 'cloud'):
            html = render_home(projected, scope=scope)
            assert ('待核正文 SZ000520 / cn:1225680913' in html) is visible
            assert ('剩余批次 0' in html) is visible
            assert ('新目录证明到达或到达目标日截止' in html) is visible
            assert 'untrusted-field' not in html
    account['sessions'][NEXT]['plan'] = {'target_session': NEXT, 'status': 'EMPTY',
        'frozen_at': now, 'order_count': 0}
    journal = journal_at(now, [phase], state='COMPLETE')
    frozen = project_status(home_settings, now=now, facts=facts, journal=journal)['strategy_four']
    assert frozen['state'] == 'COMPLETE' and 'wake_condition' not in frozen
    account['sessions'][NEXT]['plan'] = None
    missed = project_status(home_settings, now=NEXT + 'T09:01:00+08:00', facts=facts,
                            journal=journal)['strategy_four']
    assert missed['state'] == 'MISSED' and missed['missing_documents'] == [doc]


def test_s4_report_uses_opaque_account_id_before_display_truncation(home_settings):
    identity = '策略四' * 50
    home_settings.raw['strategy_four'] = {'enabled': True, 'account_id': identity}
    facts = account_facts()
    add_strategy_four(facts, identity, simulation_start_session=NEXT)
    result = project_status(home_settings, now='2026-11-02T20:00:00+08:00', facts=facts)
    row = nodes(result)['report_plan']['accounts'][-1]
    assert row['account_id'] == identity[:128]
    assert row['detail'] == '等待计划冻结'


def test_home_projects_upload_slot_without_modifying_business_cutoff(home_settings, monkeypatch):
    if find_spec('china_stock_sim.publishing') is None:
        pytest.skip('Local publishing component is not installed')
    publication = {'state': 'COMPLETE', 'scheduled_for': '2026-11-02T09:00:00+08:00',
                   'last_success_slot': '2026-11-02T09:00:00+08:00',
                   'next_due_at': '2026-11-02T09:30:00+08:00',
                   'schedule': 'Asia/Shanghai every half hour; catch up the latest due slot only'}
    monkeypatch.setattr('china_stock_sim.publishing.state.read_publication_status',
                        lambda *args, **kwargs: publication)
    value = project_status(home_settings)
    assert value['publication'] == publication
    assert nodes(value)['morning_plan']['deadline_at'] == '2026-11-02T09:00:00+08:00'


@pytest.mark.parametrize(('remote', 'expected'), [(3, '云端 3'), (None, '云端修订待核'), (4, None)])
def test_s4_delivery_revision_reaches_local_home(home_settings, monkeypatch, remote, expected):
    if find_spec('china_stock_sim.publishing') is None:
        pytest.skip('Local publishing component is not installed')
    facts = account_facts()
    add_strategy_four(facts)
    revisions = {item['account_id']: 4 for item in facts['accounts'][:3]}
    if remote is not None:
        revisions['S4'] = remote
    monkeypatch.setattr('china_stock_sim.publishing.state.read_publication_status',
                        lambda *a, **kw: {'last_success_at': '2026-11-02T09:00:00+08:00',
                                          'trading_revisions': revisions})
    html = render_home(project_status(home_settings, facts=facts))
    if expected:
        assert f'S4（本机 4，{expected}）' in html
    else:
        assert '待同步的交易页修订' not in html


def final_statement(facts, *, day=TODAY):
    for row in facts['accounts']:
        row['settled_through'] = row['valued_through'] = day
        row['sessions'][day]['statement'] = {'accounting_status': 'COMPLETE',
            'valuation_status': 'FINAL', 'processed_at': day + 'T18:20:00+08:00',
            'statement_revision': 1, 'requires_restatement': False}


def test_old_completed_cycle_cannot_green_today_or_select_wrong_next_plan(home_settings):
    journal = journal_at('2026-11-02T08:00:00+08:00',
        [{'phase': name, 'state': 'COMPLETE'} for name in ('data', 'settlement', 'backup')],
        state='COMPLETE', session=PREVIOUS, target=TODAY)
    result = project_status(home_settings, journal=journal)
    assert result['summary']['state'] == 'SCHEDULED'
    assert result['current_run']['state'] == 'COMPLETE'
    assert result['current_run']['session'] == PREVIOUS
    assert result['calendar']['completed_session'] == PREVIOUS
    assert nodes(result)['morning_plan']['state'] == 'COMPLETE'
    assert nodes(result)['next_plan']['target_session'] == NEXT
    for key in ('data', 'input_review', 'settlement', 'report_daily', 'next_plan', 'report_plan', 'backup'):
        assert nodes(result)[key]['state'] == 'SCHEDULED', key
    assert nodes(result)['month_end']['state'] == 'NOT_REQUIRED'


@pytest.mark.parametrize(('at', 'expected'), [('18:09:59', 'SCHEDULED'), ('18:10:00', 'PENDING'),
                                            ('18:59:59', 'PENDING'),
                                            ('19:00:00', 'PENDING')])
def test_real_1810_boundary(home_settings, at, expected):
    result = project_status(home_settings, now=TODAY + 'T' + at + '+08:00')
    assert nodes(result)['data']['state'] == expected
    assert nodes(result)['data']['session'] == TODAY
    assert nodes(result)['data']['scheduled_at'] == TODAY + 'T18:10:00+08:00'
    assert result['automatic_execution']['quiet'] is False


def test_quiet_window_does_not_shorten_source_retry_after(home_settings):
    home_settings.raw['schedule'].update(quiet_start='17:00', quiet_end='19:00')
    journal = journal_at(TODAY + 'T18:30:00+08:00', [
        {'phase': 'data', 'state': 'WAITING', 'result': {
            'reason': 'RETRY_COOLDOWN', 'next_retry_at': TODAY + 'T19:30:00+08:00'}}],
        state='PARTIAL')
    result = project_status(home_settings, now=TODAY + 'T18:45:00+08:00', journal=journal)
    node = nodes(result)['data']
    assert node['state'] == 'COOLDOWN'
    assert node['next_retry_at'] == TODAY + 'T19:30:00+08:00'
    assert result['automatic_execution']['next_allowed_at'] == TODAY + 'T19:00:00+08:00'


@pytest.mark.parametrize(('at', 'expected'), [('08:59:59', 'PENDING'), ('09:00:00', 'MISSED')])
def test_plan_cutoff_equality_without_frozen_facts(home_settings, at, expected):
    result = project_status(home_settings, now=TODAY + 'T' + at + '+08:00',
                            facts=account_facts(frozen=False))
    assert nodes(result)['morning_plan']['state'] == expected
    assert nodes(result)['morning_plan']['deadline_at'] == TODAY + 'T09:00:00+08:00'
    assert nodes(result)['morning_plan']['scheduled_at'] == PREVIOUS + 'T18:10:00+08:00'


def test_empty_frozen_plan_stays_complete_after_cutoff(home_settings):
    facts = account_facts()
    for row in facts['accounts']:
        row['sessions'][TODAY]['plan'].update(status='EMPTY', order_count=0)
    result = project_status(home_settings, facts=facts)
    assert nodes(result)['morning_plan']['state'] == 'COMPLETE'
    assert all('空计划' in row['detail'] for row in nodes(result)['morning_plan']['accounts'])


def test_timezone_midnight_and_nontrading_maintenance_use_exchange_calendar(home_settings):
    result = project_status(home_settings, now='2026-11-01T16:00:00+00:00')
    assert result['today'] == TODAY
    assert result['sampled_at'] == TODAY + 'T00:00:00+08:00'
    holiday = project_status(home_settings, now='2026-11-01T12:00:00+08:00')
    assert holiday['calendar']['is_trading_day'] is False
    assert nodes(holiday)['data']['session'] == PREVIOUS
    assert nodes(holiday)['morning_plan']['target_session'] == TODAY
    assert '非交易日' in holiday['summary']['detail']


@pytest.mark.parametrize('calendar', [[], CALENDAR[:-4], [*CALENDAR, CALENDAR[0]]])
def test_missing_future_or_corrupt_calendar_is_unknown_not_weekday_guess(home_settings, calendar):
    result = project_status(home_settings, calendar=calendar)
    assert result['calendar']['state'] == 'UNKNOWN'
    assert result['summary']['state'] == 'UNKNOWN'
    assert all(row['state'] != 'COMPLETE' for row in result['nodes'])


@pytest.mark.parametrize(('observed', 'birth', 'expected'), [
    ({'state': 'ALIVE', 'birth': 'born-1'}, 'born-1', 'RUNNING'),
    ({'state': 'ALIVE', 'birth': 'reused-pid'}, 'born-1', 'INTERRUPTED'),
    ({'state': 'DEAD', 'birth': None}, 'born-1', 'INTERRUPTED'),
    ({'state': 'UNKNOWN', 'birth': None}, 'born-1', 'UNKNOWN'),
    ({'state': 'ALIVE', 'birth': None}, 'born-1', 'UNKNOWN'),
    ({'state': 'ALIVE', 'birth': 'born-1'}, None, 'UNKNOWN'),
])
def test_process_birth_identity_and_readonly_interrupt_projection(home_settings, observed, birth, expected):
    now = '2026-11-02T20:00:00+08:00'
    journal = journal_at(now, [{'phase': 'backup', 'state': 'RUNNING'}], birth=birth)
    original = deepcopy(journal)
    result = project_status(home_settings, now=now, journal=journal, process_probe=lambda pid: observed)
    assert result['current_run']['state'] == expected
    assert journal == original
    if expected == 'RUNNING':
        assert result['current_run']['phase'] == 'backup'
        assert nodes(result)['backup']['state'] == 'RUNNING'
        assert result['summary']['state'] == 'RUNNING'
    else:
        assert result['current_run']['phase'] is None


def test_process_probe_exception_and_old_missing_birth_do_not_claim_alive(home_settings):
    def unavailable(pid):
        raise PermissionError('private process details')
    journal = journal_at('2026-11-02T10:00:00+08:00', [{'phase': 'backup', 'state': 'RUNNING'}])
    assert project_status(home_settings, journal=journal, process_probe=unavailable)['current_run']['state'] == 'UNKNOWN'
    journal['runs']['run-1']['attempts'][0]['metadata'].pop('process_birth')
    assert project_status(home_settings, journal=journal)['current_run']['state'] == 'UNKNOWN'


def test_active_phase_uses_latest_state_of_same_phase_identity(home_settings):
    now = '2026-11-02T20:00:00+08:00'
    journal = journal_at(now, [
        {'phase': 'settlement', 'account_id': 'S1', 'state': 'RUNNING'},
        {'phase': 'close', 'account_id': 'S1', 'state': 'RUNNING'},
        {'phase': 'close', 'account_id': 'S1', 'state': 'COMPLETE'},
        {'phase': 'settlement', 'account_id': 'S1', 'state': 'COMPLETE'},
        {'phase': 'backup', 'state': 'RUNNING'}])
    result = project_status(home_settings, now=now, journal=journal)
    assert result['current_run']['phase'] == 'backup'
    assert result['current_run']['phase_started_at']
    assert result['current_run']['finished_at'] is None


def test_account_failure_waiting_and_success_remain_separate(home_settings):
    now = '2026-11-02T20:00:00+08:00'
    journal = journal_at(now, [
        {'phase': 'input_review', 'account_id': 'S1', 'state': 'COMPLETE'},
        {'phase': 'input_review', 'account_id': 'S1-LT', 'state': 'FAILED',
         'result': {'reason': 'ACCOUNT_UNAVAILABLE'}},
        {'phase': 'input_review', 'account_id': 'LLM', 'state': 'WAITING',
         'result': {'reason': 'RETRY_COOLDOWN', 'next_retry_at': '2026-11-02T20:15:00+08:00'}}],
        state='PARTIAL')
    result = project_status(home_settings, now=now, journal=journal)
    states = {row['account_id']: row['state'] for row in nodes(result)['input_review']['accounts']}
    assert states == {'S1': 'COMPLETE', 'S1-LT': 'FAILED', 'LLM': 'COOLDOWN'}
    assert nodes(result)['input_review']['state'] == 'FAILED'


def test_latest_phase_failure_cannot_be_overridden_by_older_completion(home_settings):
    now = '2026-11-02T20:00:00+08:00'
    journal = journal_at(now, [{'phase': 'data', 'state': 'COMPLETE'},
                              {'phase': 'data', 'state': 'FAILED'}], state='PARTIAL')
    assert nodes(project_status(home_settings, now=now, journal=journal))['data']['state'] == 'FAILED'


def test_old_no_phase_cycle_only_ledger_facts_can_prove_completion(home_settings):
    facts = account_facts()
    final_statement(facts)
    journal = journal_at('2026-11-02T20:00:00+08:00', state='COMPLETE')
    journal['runs']['run-1']['attempts'][0].pop('phases')
    result = project_status(home_settings, now='2026-11-02T20:00:00+08:00', facts=facts, journal=journal)
    assert nodes(result)['settlement']['state'] == 'COMPLETE'
    for account in nodes(result)['settlement']['accounts']:
        assert all(p['label'] == '近期日志无独立回执' for p in account['phases'][:-1])
    assert nodes(result)['backup']['state'] != 'COMPLETE'
    assert nodes(result)['report_daily']['state'] != 'COMPLETE'
    assert nodes(result)['report_plan']['state'] != 'COMPLETE'
    assert result['summary']['state'] != 'COMPLETE'


def test_reports_are_distinct_and_latest_unpublished_revision_stays_pending(home_settings):
    now = '2026-11-02T20:00:00+08:00'
    facts = account_facts()
    final_statement(facts)
    facts['accounts'][0]['report_revision'] = 5
    for account in facts['accounts'][:2]:
        account['sessions'][NEXT]['plan'] = {
            'target_session': NEXT, 'status': 'EMPTY', 'frozen_at': TODAY + 'T19:00:00+08:00',
        }
    journal = journal_at(now, [{'phase': 'report_daily', 'state': 'COMPLETE'},
                              {'phase': 'report_plan', 'state': 'COMPLETE'}], state='COMPLETE')
    result = project_status(home_settings, now=now, facts=facts, journal=journal)
    assert nodes(result)['report_daily']['state'] == 'COMPLETE'
    rows = {row['account_id']: row for row in nodes(result)['report_plan']['accounts']}
    assert rows['S1']['state'] == 'WAITING_UPSTREAM'
    assert rows['S1-LT']['state'] == 'COMPLETE'
    assert (rows['LLM']['state'], rows['LLM']['detail']) == ('WAITING_UPSTREAM', '等待计划冻结')


def test_daily_report_cannot_claim_an_unpublished_later_statement(home_settings):
    now = '2026-11-02T20:00:00+08:00'
    facts = account_facts()
    final_statement(facts)
    account = facts['accounts'][0]
    account['report_revision'] += 1
    account['sessions'][TODAY]['statement']['processed_at'] = TODAY + 'T19:59:30+08:00'
    journal = journal_at(now, [{'phase': 'report_daily', 'state': 'COMPLETE'}], state='COMPLETE')
    report = nodes(project_status(home_settings, now=now, facts=facts, journal=journal))['report_daily']
    assert report['accounts'][0]['state'] == 'WAITING_UPSTREAM'
    assert all(row['state'] == 'COMPLETE' for row in report['accounts'][1:])


def test_restate_marker_and_missing_statement_cannot_be_hidden_by_complete_phase(home_settings):
    now = '2026-11-02T20:00:00+08:00'
    facts = account_facts()
    final_statement(facts)
    facts['accounts'][0]['restate_from'] = TODAY
    facts['accounts'][1]['sessions'][TODAY]['statement'] = None
    journal = journal_at(now, [{'phase': 'settlement', 'state': 'COMPLETE'}], state='COMPLETE')
    result = project_status(home_settings, now=now, facts=facts, journal=journal)
    states = {row['account_id']: row['state'] for row in nodes(result)['settlement']['accounts']}
    assert states == {'S1': 'WAITING_DATA', 'S1-LT': 'UNKNOWN', 'LLM': 'COMPLETE'}


def test_committed_frozen_plan_survives_process_exit_before_phase_end(home_settings):
    now = '2026-11-02T08:00:00+08:00'
    journal = journal_at(now, [{'phase': 'plan', 'state': 'RUNNING', 'account_id': 'S1'}],
                         session=PREVIOUS, target=TODAY)
    result = project_status(home_settings, now=now, journal=journal,
                            process_probe=lambda pid: {'state': 'DEAD', 'birth': None})
    assert result['current_run']['state'] == 'INTERRUPTED'
    assert nodes(result)['morning_plan']['state'] == 'COMPLETE'


@pytest.mark.parametrize(('reason', 'expected'), [
    ('COMPLETE_BACKUP_ALREADY_EXISTS', 'COMPLETE'), ('NOT_DUE', 'NOT_REQUIRED'),
    ('EXECUTION_DISABLED', 'DISABLED'), ('UNEXPLAINED_SKIP', 'UNKNOWN')])
def test_skipped_is_not_unconditionally_complete(home_settings, reason, expected):
    now = '2026-11-02T20:00:00+08:00'
    journal = journal_at(now, [{'phase': 'backup', 'state': 'SKIPPED',
                              'result': {'reason': reason}}], state='COMPLETE')
    assert nodes(project_status(home_settings, now=now, journal=journal))['backup']['state'] == expected


def test_month_end_partial_pool_refresh_is_not_complete(home_settings):
    now = '2026-11-01T12:00:00+08:00'
    journal = journal_at(now, [{'phase': 'month_end', 'state': 'COMPLETE',
                              'result': {'completion': False, 'state': 'PARTIAL'}}],
                         state='PARTIAL', session=PREVIOUS, target=TODAY)
    result = project_status(home_settings, now=now, journal=journal)
    assert nodes(result)['month_end']['session'] == PREVIOUS
    assert nodes(result)['month_end']['state'] == 'UNKNOWN'
    assert len(nodes(result)['month_end']['details']) == 3
    assert all(row['state'] != 'COMPLETE' for row in nodes(result)['month_end']['details'])


def test_pending_old_month_end_stays_visible_on_a_non_month_end_trading_day(home_settings):
    now = '2026-11-02T10:00:00+08:00'
    journal = journal_at(now, [{'phase': 'month_end', 'state': 'WAITING',
        'result': {'next_retry_at': '2026-11-02T10:15:00+08:00', 'reason': 'RETRY_COOLDOWN'}}],
        state='PARTIAL', session=PREVIOUS, target=TODAY)
    result = project_status(home_settings, now=now, journal=journal)
    month = nodes(result)['month_end']
    assert month['state'] == 'COOLDOWN'
    assert month['session'] == PREVIOUS and month['target_session'] == TODAY
    assert month['scheduled_at'] == PREVIOUS + 'T18:10:00+08:00'
    assert nodes(result)['data']['state'] == 'SCHEDULED'


def test_maintenance_overrides_header_without_erasing_durable_plan(home_settings):
    path = home_settings.root / 'data/state/dashboard-maintenance.json'
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({'active': True, 'private_reason': 'https://secret.example/token'}))
    result = project_status(home_settings)
    assert result['summary']['state'] == 'MAINTENANCE'
    assert nodes(result)['morning_plan']['state'] == 'COMPLETE'
    assert 'secret.example' not in json.dumps(result)
    path.write_text('{broken')
    before = path.read_bytes()
    assert project_status(home_settings)['summary']['state'] == 'UNKNOWN'
    assert path.read_bytes() == before


def test_disabled_inactive_and_empty_accounts_are_not_success(home_settings):
    assert project_status(home_settings, facts=account_facts(start=None))['summary']['state'] == 'DISABLED'
    assert project_status(home_settings, facts={'state': 'READY', 'accounts': []})['summary']['state'] == 'NOT_REQUIRED'
    home_settings.raw['market']['enabled'] = False
    assert nodes(project_status(home_settings))['data']['state'] == 'DISABLED'
    home_settings.raw['strategies']['s1']['enabled'] = False
    result = project_status(home_settings, facts=account_facts(frozen=False), now='2026-11-02T08:00:00+08:00')
    assert nodes(result)['morning_plan']['accounts'][0]['state'] == 'DISABLED'


def test_bounded_whitelist_omits_error_bodies_credentials_and_audit_objects(home_settings):
    now = '2026-11-02T20:00:00+08:00'
    journal = journal_at(now, [{'phase': 'data', 'state': 'FAILED', 'result': {
        'reason': 'https://token@private.example', 'input_bundle': 'SECRET' * 10000,
        'response': 'SECRET', 'traceback': '/Users/private/secret'}}], state='PARTIAL')
    facts = account_facts()
    facts['accounts'][0]['sessions'][TODAY]['display_name'] = '/Users/private/secret'
    result = project_status(home_settings, now=now, journal=journal, facts=facts)
    text = json.dumps(result, ensure_ascii=False)
    assert not any(value in text for value in ('SECRET', 'private.example', '/Users/', 'input_bundle', 'traceback'))
    assert len(text) < 30_000
    facts['accounts_truncated'] = True
    assert project_status(home_settings, facts=facts)['summary']['state'] == 'UNKNOWN'


def test_corrupt_journal_does_not_reset_or_claim_complete(home_settings):
    assert project_status(home_settings, journal={'runs': []})['summary']['state'] == 'UNKNOWN'
    assert project_status(home_settings, journal={'schema_version': 9, 'runs': {}})['summary']['state'] == 'UNKNOWN'
    result = project_status(home_settings, journal={'state': 'RUNNING', 'current_run': {'pid': 5}})
    assert result['current_run']['state'] == 'UNKNOWN'


def test_future_phase_cannot_fall_back_to_older_success(home_settings):
    now = '2026-11-02T20:00:00+08:00'
    journal = journal_at(now, [{'phase': 'data', 'state': 'COMPLETE'},
        {'phase': 'data', 'state': 'FAILED', 'recorded_at': '2026-11-02T21:00:00+08:00'}], state='PARTIAL')
    assert nodes(project_status(home_settings, now=now, journal=journal))['data']['state'] == 'UNKNOWN'


def test_global_phase_cannot_erase_explicit_peer_failure_in_same_attempt(home_settings):
    now = '2026-11-02T20:00:00+08:00'
    journal = journal_at(now, [{'phase': 'input_review', 'account_id': 'S1', 'state': 'FAILED'},
                              {'phase': 'input_review', 'state': 'COMPLETE'}], state='PARTIAL')
    result = project_status(home_settings, now=now, journal=journal)
    assert {r['account_id']: r['state'] for r in nodes(result)['input_review']['accounts']} == {
        'S1': 'FAILED', 'S1-LT': 'COMPLETE', 'LLM': 'COMPLETE'}


def test_review_uses_dated_receipts_when_recent_phase_rotates_out(home_settings):
    home_settings.raw['strategy_four'] = {'enabled': True, 'account_id': 'S4'}
    now = TODAY + 'T10:00:00+08:00'
    facts = account_facts(start=PREVIOUS)
    s4 = add_strategy_four(facts, settled_through=PREVIOUS, valued_through=PREVIOUS)
    s4['sessions'][TODAY].update(plan=None, no_plan_reason='MISSED_CUTOFF')
    phases = [{'phase': 'input_review', 'account_id': ac, 'state': 'COMPLETE',
               'result': {'state': 'ALREADY_APPLIED', 'changed': False}} for ac in ('S1', 'S1-LT')]
    journal = journal_at(now, phases, session=PREVIOUS, target=TODAY, state='PARTIAL')
    key = f'statement-inputs:{PREVIOUS}:LLM'
    journal['tasks'][key] = {'key': key, 'state': 'COMPLETE', 'recorded_at': PREVIOUS + 'T20:00:00+08:00',
                             'result': {'state': 'ALREADY_APPLIED', 'session': PREVIOUS, 'changed': False}}
    finance = f'archive-finance:{PREVIOUS}:{TODAY}'
    journal['tasks'][finance] = {'key': finance, 'state': 'COMPLETE', 'recorded_at': now, 'result': {
        'S4': {'state': 'MISSED_CUTOFF', 'plan_id': None, 'confirmed_at': TODAY + 'T09:30:00+08:00'}}}
    def sample():
        return project_status(home_settings, facts=facts, journal=journal, now=now)
    def rows(value):
        return {v['account_id']: v for v in nodes(value['evening'])['input_review']['accounts']}
    value = sample()
    assert nodes(value['evening'])['input_review']['detail'] == '已完成 4 户'
    assert nodes(value)['input_review']['state'] == 'SCHEDULED'
    assert rows(value)['S1']['detail'] == '已复查，无新增账务变化'
    assert all(rows(value)[ac]['reason'] == 'REVIEW_RECEIPT_REUSED' for ac in ('LLM', 'S4'))
    # A different date or a newly pending restatement cannot establish completion.
    journal['tasks'][key]['result']['session'] = TODAY
    s4['restate_from'] = PREVIOUS
    assert rows(sample())['LLM']['state'] == 'UNKNOWN'
    assert rows(sample())['S4']['state'] == 'WAITING_UPSTREAM'
    journal['tasks'][key]['result']['session'] = PREVIOUS
    journal['runs']['run-1']['attempts'][0]['phases'].append({
        'phase': 'input_review', 'account_id': 'LLM', 'state': 'FAILED', 'session': PREVIOUS,
        'target_session': TODAY, 'recorded_at': now, 'result': {'state': 'ERROR'}})
    assert rows(sample())['LLM']['state'] == 'FAILED'


def test_same_clock_new_current_attempt_wins_over_lexical_run_id_order(home_settings):
    now = '2026-11-02T20:00:00+08:00'
    journal = journal_at(now, [{'phase': 'data', 'state': 'COMPLETE'}], state='COMPLETE')
    old = deepcopy(journal['runs']['run-1'])
    old['run_id'] = 'z-old-run'
    old['attempts'][0]['phases'][0]['state'] = 'FAILED'
    journal['runs']['z-old-run'] = old
    result = project_status(home_settings, now=now, journal=journal)
    assert nodes(result)['data']['state'] == 'COMPLETE'


def test_one_unknown_account_does_not_hide_other_frozen_plans(home_settings):
    facts = account_facts()
    facts['accounts'][0] = {'account_id': 'S1', 'strategy_id': 'S1', 'state': 'UNKNOWN', 'sessions': {}}
    result = project_status(home_settings, facts=facts)
    assert {r['account_id']: r['state'] for r in nodes(result)['morning_plan']['accounts']} == {
        'S1': 'UNKNOWN', 'S1-LT': 'COMPLETE', 'LLM': 'COMPLETE'}


def test_all_business_nodes_complete_requires_current_date_rows_and_both_reports(home_settings):
    now = '2026-11-02T20:30:00+08:00'
    facts = account_facts()
    final_statement(facts)
    for account in facts['accounts']:
        account['sessions'][NEXT]['plan'] = {'plan_id': 'next', 'target_session': NEXT,
            'status': 'EMPTY', 'frozen_at': '2026-11-02T20:00:00+08:00', 'order_count': 0}
    phases = [{'phase': name, 'state': 'COMPLETE'} for name in (
        'data', 'input_review', 'settlement', 'report_daily', 'plan', 'report_plan', 'backup')]
    journal = journal_at(now, phases, state='COMPLETE')
    result = project_status(home_settings, now=now, facts=facts, journal=journal)
    assert result['summary']['state'] == 'COMPLETE'
    assert all(row['state'] in {'COMPLETE', 'NOT_REQUIRED'} for row in result['nodes'])
    # Even a terminal COMPLETE run cannot certify a missing current financial result.
    facts['accounts'][0]['sessions'][TODAY]['statement'] = None
    assert project_status(home_settings, now=now, facts=facts, journal=journal)['summary']['state'] == 'UNKNOWN'


def test_two_scheduler_processes_are_independent_and_private_launchctl_fields_omitted(home_settings):
    value = build_status(home_settings, now=datetime.fromisoformat('2026-11-02T10:00:00+08:00'),
        calendar=CALENDAR, journal={'runs': {}}, ledger_facts=account_facts(),
        scheduler_info={'workflow': {'state': 'INSTALLED', 'loaded': True,
            'runtime': {'state': 'IDLE', 'pid': None, 'last_exit_code': 0},
            'plist_path': '/Users/private/secret', 'environment': {'TOKEN': 'SECRET'}},
            'monitor': {'state': 'INSTALLED', 'runtime': {'state': 'RUNNING', 'pid': 99, 'last_exit_code': 0}}})
    assert value['scheduler']['workflow']['runtime']['state'] == 'IDLE'
    assert value['scheduler']['monitor']['runtime']['state'] == 'RUNNING'
    assert 'SECRET' not in json.dumps(value) and '/Users/' not in json.dumps(value)


def _put(db, table, account, identity, data):
    db.execute(f'INSERT INTO {table}(account_id,id,data) VALUES (?,?,?)',
               (account, identity, json.dumps(data)))


@pytest.mark.parametrize(('persisted', 'phase_state', 'result_state', 'reason', 'at', 'expected'), [
    (True, 'SKIPPED', 'SKIPPED', 'FROZEN_PLAN_EXISTS', '08:30:00', 'COMPLETE'),
    (True, 'SKIPPED', 'SKIPPED', 'FROZEN_PLAN_EXISTS', '10:00:00', 'COMPLETE'),
    (False, 'SKIPPED', 'SKIPPED', 'FROZEN_PLAN_EXISTS', '08:30:00', 'UNKNOWN'),
    (True, 'FAILED', 'FAILED', 'FROZEN_PLAN_EXISTS', '08:30:00', 'UNKNOWN'),
    (False, 'FAILED', 'FAILED', 'FROZEN_PLAN_EXISTS', '08:30:00', 'FAILED'),
    (True, 'SKIPPED', 'INTEGRITY_ERROR', 'FROZEN_PLAN_EXISTS', '08:30:00', 'UNKNOWN'),
    (False, 'SKIPPED', 'INTEGRITY_ERROR', 'FROZEN_PLAN_EXISTS', '08:30:00', 'FAILED'),
    (True, 'SKIPPED', 'SKIPPED', 'UNEXPLAINED_SKIP', '08:30:00', 'UNKNOWN'),
])
def test_persisted_frozen_plan_and_real_journal_reuse_remain_consistent(
        home_settings, persisted, phase_state, result_state, reason, at, expected):
    """Read both durable sources through build_status, including the actual workflow reason."""
    initialize(home_settings)
    with sqlite3.connect(home_settings.database) as db:
        state = json.loads(db.execute('SELECT data FROM account_state WHERE account_id=?',
                                       ('S1',)).fetchone()[0])
        state.update(simulation_start_session=TODAY, account_revision=2,
                     report_revision=4, last_rendered_revision=4)
        db.execute('UPDATE account_state SET data=? WHERE account_id=?', (json.dumps(state), 'S1'))
        if persisted:
            _put(db, 'plans', 'S1', 'frozen-reuse', {'plan_id': 'frozen-reuse',
                'target_session': TODAY, 'status': 'FROZEN',
                'frozen_at': '2026-11-01T21:00:00+08:00', 'order_ids': ['one']})
    journal = WorkflowJournal(home_settings)
    started = datetime.fromisoformat(TODAY + 'T08:00:00+08:00')
    journal.start('frozen-reuse-check', now=started,
                  metadata={'business_session': PREVIOUS, 'target_session': TODAY})
    identity = {'session': PREVIOUS, 'target_session': TODAY, 'account_id': 'S1'}
    journal.phase('frozen-reuse-check', 'plan', now=started, state='RUNNING', **identity)
    journal.phase('frozen-reuse-check', 'plan', now=started + timedelta(seconds=1),
                  state=phase_state, result={'state': result_state, 'reason': reason}, **identity)
    journal.finish('frozen-reuse-check', now=started + timedelta(seconds=2), state='COMPLETE')
    before = file_hashes(home_settings.root)
    result = build_status(home_settings, now=datetime.fromisoformat(TODAY + 'T' + at + '+08:00'),
                          calendar=CALENDAR, scheduler_info={})
    row = next(row for row in nodes(result)['morning_plan']['accounts'] if row['account_id'] == 'S1')
    assert row['state'] == expected
    assert file_hashes(home_settings.root) == before


def test_monitoring_missing_database_never_creates_directories(home_settings):
    before = file_hashes(home_settings.root)
    value = read_runtime_facts(home_settings, [TODAY])
    assert value['state'] == 'MISSING'
    assert file_hashes(home_settings.root) == before
    assert not home_settings.database.exists()


def test_monitoring_reads_latest_scalar_facts_and_retains_restatement_boundary(home_settings):
    initialize(home_settings)
    with sqlite3.connect(home_settings.database) as db:
        state = json.loads(db.execute('SELECT data FROM account_state WHERE account_id=?', ('S1',)).fetchone()[0])
        state.update(simulation_start_session=TODAY, account_revision=2,
                     report_revision=4, last_rendered_revision=3, restate_from=TODAY)
        db.execute('UPDATE account_state SET data=? WHERE account_id=?', (json.dumps(state), 'S1'))
        _put(db, 'plans', 'S1', 'p', {'plan_id': 'p', 'target_session': TODAY, 'status': 'EMPTY',
            'frozen_at': '2026-11-01T21:00:00+08:00', 'order_ids': [],
            'input_bundle': {'secret': 'NEVER_RENDER' * 10000}})
        for revision in (1, 2):
            _put(db, 'daily_nav', 'S1', f'{TODAY}:{revision}', {'session': TODAY,
                'statement_revision': revision, 'accounting_status': 'COMPLETE', 'valuation_status': 'FINAL',
                'processed_at': TODAY + 'T18:30:00+08:00', 'data_evidence': ['NEVER_RENDER']})
        _put(db, 'orders', 'S1', 'o', {'target_session': TODAY, 'status': 'PENDING', 'code': 'SH600000'})
    before = file_hashes(home_settings.root)
    value = read_runtime_facts(home_settings, [TODAY, TODAY])
    row = next(r for r in value['accounts'] if r['account_id'] == 'S1')
    assert value['state'] == 'READY'
    assert value['sessions'] == [TODAY]
    assert row['sessions'][TODAY]['plan']['status'] == 'EMPTY'
    assert row['sessions'][TODAY]['statement']['statement_revision'] == 2
    assert row['sessions'][TODAY]['statement']['requires_restatement'] is True
    assert row['sessions'][TODAY]['pending_order_count'] == 1
    assert 'NEVER_RENDER' not in json.dumps(value)
    assert file_hashes(home_settings.root) == before


def test_monitoring_account_corruption_isolated_and_database_corruption_unknown(home_settings):
    initialize(home_settings)
    with sqlite3.connect(home_settings.database) as db:
        db.execute("UPDATE account_state SET data=json_set(data,'$.account_revision','bad') WHERE account_id='S1'")
    value = read_runtime_facts(home_settings, [TODAY])
    assert value['state'] == 'PARTIAL'
    assert {r['account_id']: r['state'] for r in value['accounts']} == {
        'LLM': 'READY', 'S1': 'UNKNOWN', 'S1-LT': 'READY'}
    home_settings.database.write_bytes(b'bad database bytes')
    before = home_settings.database.read_bytes()
    assert read_runtime_facts(home_settings, [TODAY])['state'] == 'UNKNOWN'
    assert home_settings.database.read_bytes() == before


def test_monitoring_does_not_wait_for_workspace_writer_and_reads_committed_sql_snapshot(home_settings):
    initialize(home_settings)
    with writer_lock(home_settings), sqlite3.connect(home_settings.database) as writer:
        writer.execute('BEGIN IMMEDIATE')
        writer.execute("UPDATE account_state SET data=json_set(data,'$.account_revision',99) WHERE account_id='S1'")
        value = read_runtime_facts(home_settings, [TODAY])
        assert value['state'] == 'READY'
        assert next(r for r in value['accounts'] if r['account_id'] == 'S1')['account_revision'] == 0
        writer.rollback()


def test_status_never_calls_full_business_or_audit_api(home_settings, monkeypatch):
    from china_stock_sim.application.workflow import WorkflowApplication
    from china_stock_sim.ledger import LedgerService
    from china_stock_sim.market.service import MarketDataService

    def forbidden(*args, **kwargs):
        raise AssertionError('business or heavy audit called')

    for name in ('inspect', 'run'):
        monkeypatch.setattr(WorkflowApplication, name, forbidden)
    for name in ('report_snapshot', 'get_strategy_decision', 'verify_backup', 'backup'):
        monkeypatch.setattr(LedgerService, name, forbidden)
    monkeypatch.setattr(MarketDataService, 'update', forbidden)
    initialize(home_settings)
    before = file_hashes(home_settings.root)
    result = build_status(home_settings, now=datetime.fromisoformat('2026-11-02T10:00:00+08:00'),
                          journal={'runs': {}, 'tasks': {}}, calendar=CALENDAR, scheduler_info={})
    assert result['summary']['state'] == 'DISABLED'
    assert file_hashes(home_settings.root) == before


def test_date_scope_limit_is_explicit_and_unknown_is_not_zero(home_settings):
    with pytest.raises(ValueError):
        read_runtime_facts(home_settings, [(datetime(2026, 11, 1) + timedelta(days=i)).date().isoformat()
                                          for i in range(13)])
    result = project_status(home_settings, facts={'state': 'UNKNOWN', 'accounts': []})
    assert result['summary']['state'] == 'UNKNOWN'
    assert result['accounts'] == []
    with pytest.raises(ValueError):
        build_status(home_settings, now=datetime(2026, 11, 2), calendar=CALENDAR, journal={}, ledger_facts={})


def test_missed_freeze_and_active_backup_visible_together(home_settings):
    home_settings.raw['strategy_four'] = {'enabled': True, 'account_id': 'S4'}
    facts = account_facts(start=PREVIOUS)
    fourth = add_strategy_four(facts)
    fourth['sessions'][TODAY]['plan'] = None
    now = TODAY + 'T10:30:00+08:00'
    history = journal_at(now, [{'phase': 'data', 'state': 'COMPLETE'}, {'phase': 'backup', 'state': 'RUNNING'}],
                         session=PREVIOUS, target=TODAY)
    history['run_count'] = 100
    history['evenings'] = {TODAY: {'session': PREVIOUS, 'started_at': PREVIOUS + 'T19:00:00+08:00',
        'deliveries': {'daily-old': {'versions': [], 'captured_at': PREVIOUS + 'T21:00:00+08:00'},
                       'daily-later': {'versions': [], 'verified_at': TODAY + 'T10:12:00+08:00'}}}}
    value = project_status(home_settings, now=now, facts=facts, journal=history)
    for scope in ('local', 'cloud'):
        page = render_home(value, scope=scope)
        visible = page.split('<script')[0]
        assert '较早的运行记录已归档' in visible
        assert '本周期 2 份 · 0 份经当前规则复验 · 2 份待确认封口' in visible
        assert '其中 1 份有历史验证记录' in visible
        assert '评估 等待前序步骤' not in visible
        assert value['evening']['latest_milestone_at'] == TODAY + 'T10:12:00+08:00'
        header = page.split('id="summary-label">')[1].split('</h2>')[0]
        assert '3/4' in header and '截止登记待核' in header and '备份' in header
        assert '截止缺单' not in header
        assert '最近一次采集结果待核' not in page
        row = page.split('data-section="morning_plan">')[1].split('</summary>')[0]
        assert '复查记录' in row and '截止' not in row


def test_backup_progress_exposes_only_operational_fields():
    from china_stock_sim.scheduler.status import _result
    observed = _result({'state': 'WAITING', 'reason': 'BACKUP_EVIDENCE_CHANGED',
                        'verification_phase': 'strategy', 'verification_progress': {
                            'units_this_call': 3, 'slice_elapsed_seconds': '13.42',
                            'dependency_id': 'a' * 64, 'invalidation': 'BACKUP_DEPENDENCIES_RECHECKING',
                            'path': '/not-for-display'}})
    assert observed['verification_phase'] == 'strategy'
    assert observed['verification_progress'] == {
        'units_this_call': 3, 'slice_elapsed_seconds': '13.42', 'dependency_id': 'a' * 64,
        'invalidation': 'BACKUP_DEPENDENCIES_RECHECKING'}


@pytest.mark.parametrize(('outcome', 'reason', 'phase_state', 'label'), [
    ('WAITING', 'BACKUP_EVIDENCE_CHANGED', 'WAITING', '等待证据稳定'),
    ('WAITING', 'BACKUP_VERIFICATION_BUDGET_EXHAUSTED', 'WAITING', '等待续核'),
    ('WAITING', 'BACKUP_VALIDATOR_RELEASE_CHANGED', 'WAITING', '等待新版续核'),
    ('READY', None, 'COMPLETE', '归档中'),
    ('COMPLETE', None, 'COMPLETE', '备份步骤已完成'),
    ('SKIPPED', 'COMPLETE_BACKUP_ALREADY_EXISTS', 'SKIPPED', '备份步骤已完成'),
])
def test_backup_node_distinguishes_captured_from_recoverable(home_settings, outcome, reason, phase_state, label):
    now = TODAY + 'T19:30:00+08:00'
    result = {'state': outcome, 'reason': reason}
    if outcome == 'WAITING':
        result.update(verification_phase='strategy', verification_progress={
            'units_this_call': 5, 'slice_elapsed_seconds': '132.4',
            'dependency_id': 'a' * 64, 'path': '/private/secret'})
    history = journal_at(now, [{'phase': 'backup', 'state': phase_state, 'result': result}])
    projected = project_status(home_settings, now=now, journal=history)
    for scope in ('local', 'cloud'):
        node = render_home(projected, scope=scope).split('data-section="backup">')[1].split('</details>')[0]
        assert label in node.split('</summary>')[0]
        if outcome == 'WAITING':
            assert '132.4' in node and '新核 5 项' in node and '最近新增进度' in node
            assert '/private/secret' not in node


def test_interrupted_backup_is_not_shown_as_still_verifying(home_settings):
    now = TODAY + 'T19:30:00+08:00'
    history = journal_at(now, [{'phase': 'backup', 'state': 'RUNNING'}], state='INTERRUPTED')
    projected = project_status(home_settings, now=now, journal=history)
    for scope in ('local', 'cloud'):
        node = render_home(projected, scope=scope).split('data-section="backup">')[1].split('</summary>')[0]
        assert '正在核验' not in node and '中断' in node


def test_data_activity_uses_only_this_invocation_and_phase(settings):
    import json
    from datetime import datetime

    from china_stock_sim.scheduler.status import _collection_activity
    at = datetime.fromisoformat('2026-11-26T07:39:59+08:00')
    identity = 'c' * 32
    folder = settings.root / 'logs/runtime/2026-11-26'
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (identity + '.jsonl')
    event = {'invocation_id': identity, 'kind': 'data_request', 'category': 'dividends',
             'recorded_at': at.isoformat()}
    path.write_text(json.dumps(event) + '\n' + json.dumps({**event, 'invocation_id': 'd'*32,
                    'category': 'events'}) + '\n' + '{"incomplete"')
    assert _collection_activity(settings, ['2026-11-26', identity], at, at) == '最近请求分红 07:39:59'
    assert _collection_activity(settings, ['2026-11-26', '../' + identity], at, at) is None


def test_backup_waiting_for_retry_keeps_badge_after_initial_schedule():
    from china_stock_sim.reporting.run_home import _timeline

    node = {'id': 'backup', 'state': 'SCHEDULED', 'scheduled_at': '2026-11-25T18:10:00+08:00',
            'next_retry_at': '2026-11-26T19:00:00+08:00',
            'backup_observation': {'reason': 'BACKUP_CAPTURED_PENDING', 'result_state': 'WAITING'}}
    html = _timeline({}, [node])
    assert 'data-state="WAITING">等待续办' in html
    assert '2026-11-26T19:00:00+08:00' in html


def test_combined_report_confirms_only_matching_statement_revisions(home_settings):
    home_settings.raw['strategy_four'] = {'enabled': True, 'account_id': 'S4'}
    facts = account_facts()
    add_strategy_four(facts)
    final_statement(facts)
    facts['accounts'][1]['report_revision'] += 1
    facts['accounts'][2]['sessions'][TODAY]['statement'] = None
    rows = nodes(project_status(home_settings, now=TODAY + 'T20:00:00+08:00',
                                facts=facts))['report_daily']['accounts']
    by_id = {row['account_id']: row for row in rows}
    assert by_id['S1']['state'] == 'COMPLETE'
    assert by_id['S1-LT']['detail'] == '等待共享报告确认最新修订'
    assert by_id['LLM']['detail'] == '等待该交易日账单'


def test_native_ready_observation_survives_rotation_and_a_partial_line(settings):
    from china_stock_sim.scheduler.status import _indicator_history
    directory = settings.root / 'logs/shutdown-indicator'
    directory.mkdir(parents=True, exist_ok=True)
    now = datetime.fromisoformat('2026-11-03T03:00:00+08:00')
    base = {'schema_version': 1, 'financial_write': False, 'test_instance': False,
            'accounts': [{'account_id': a.id, 'ready': True} for a in settings.accounts],
            'business_session': TODAY, 'target_session': NEXT,
            'display_state': 'READY', 'primary_state': 'READY', 'strategy_four': {'account_id': 'S4', 'ready': True},
            'observed_at': '2026-11-02T18:50:01Z', 'sampled_at': '2026-11-03T02:50:00.934+08:00',
            'expires_at': '2026-11-03T02:51:30+08:00'}
    (directory / 'events.previous.jsonl').write_text('{"target_session":"2026-11-03","READY"\n'
        + json.dumps(base) + '\n')
    rejected = [dict(base, **change) for change in (
        {'test_instance': True}, {'business_session': NEXT}, {'strategy_four': {'ready': False}},
        {'accounts': []}, {'strategy_four': {'account_id': 'other', 'ready': True}},
        {'sampled_at': (now + timedelta(seconds=1)).isoformat()},
        {'expires_at': base['sampled_at']}, {'display_state': 'WORKING'})]
    (directory / 'events.jsonl').write_text('\n'.join(map(json.dumps, rejected)))
    (directory / 'latest.json').write_text(json.dumps({**base, 'display_state': 'WAITING',
        'observed_at': now.isoformat(), 'expires_at': (now + timedelta(seconds=60)).isoformat()}))
    samples, latest = _indicator_history(settings, TODAY, NEXT, now, 'S4')
    assert [t.isoformat() for t in samples] == ['2026-11-03T02:50:01+08:00']
    assert latest['state'] == 'WAITING' and latest['observed_at'] == now.isoformat() and latest['fresh']
    assert not _indicator_history(settings, TODAY, NEXT, now + timedelta(minutes=2), 'S4')[1]['fresh']


def test_archived_green_requires_current_report_and_backup_to_confirm_delivery(home_settings):
    home_settings.raw['strategy_four'] = {'enabled': True, 'account_id': 'S4'}
    facts = account_facts()
    add_strategy_four(facts)
    end = TODAY + 'T20:15:00+08:00'
    green = TODAY + 'T22:00:00+08:00'
    rows = facts['accounts']
    for account in rows:
        account['sessions'][NEXT]['plan'] = {'target_session': NEXT, 'status': 'EMPTY',
                                             'frozen_at': end, 'order_count': 0}
        account['report_confirmed_at'] = TODAY + 'T21:00:00+08:00'
    versions = sorted([[a['account_id'], 2, 4] for a in rows])
    cap = {'versions': versions, 'sealed_at': TODAY + 'T21:20:00+08:00',
           'verified_at': TODAY + 'T21:30:00+08:00'}
    raw = {'evenings': {NEXT: {'started_at': TODAY + 'T19:00:00+08:00', 'deliveries': {'copy': cap}}}}
    history = home_settings.root / 'reports/dashboard-snapshots/evening-outcomes.json'
    history.parent.mkdir(parents=True, exist_ok=True)
    history.write_text(json.dumps({NEXT: {'session': TODAY, 'all_frozen_at': end, 'first_green_at': green,
                                          'delivery_versions': versions, 'delivered_at': green}}))
    def sample():
        return project_status(home_settings, facts=facts, journal=raw, now=TODAY + 'T23:00:00+08:00')['evening']
    assert sample()['first_green_at'] == green and sample()['delivered_at'] is None
    rows[0]['report_revision'] += 1
    value = sample()
    assert value['first_green_at'] == green and value['delivered_at'] is None
    rows[0]['report_revision'] -= 1
    cap['sealed_at'] = TODAY + 'T22:30:00+08:00'
    assert sample()['delivered_at'] is None


def test_future_dashboard_keeps_first_green_and_statistics_across_366_targets(home_settings):
    from datetime import date
    from pathlib import Path

    from china_stock_sim.scheduler.dashboard import refresh_dashboard
    from china_stock_sim.scheduler.evening_history import read_outcomes
    config = Path(__file__).resolve().parents[1] / 'configs/dashboard.toml'
    (home_settings.root / 'configs/dashboard.toml').write_bytes(config.read_bytes())
    target = date(2028, 1, 4)
    day = target - timedelta(days=1)
    green = f'{day}T20:10:00+08:00'
    accounts = account_facts(start=str(day), frozen=False)
    add_strategy_four(accounts, identity='S4-Independent')
    home_settings.raw['strategy_four'] = {'enabled': True, 'account_id': 'S4-Independent'}
    versions = sorted([[a['account_id'], 2, 4] for a in accounts['accounts']])
    for a in accounts['accounts']:
        a['sessions'] = {str(day): a['sessions'][TODAY], str(target): a['sessions'][NEXT]}
        a['sessions'][str(target)]['plan'] = dict(target_session=str(target), status='EMPTY',
                frozen_at=f'{day}T20:00:00+08:00', order_count=0)
        a['report_confirmed_at'] = f'{day}T20:05:00+08:00'
    history = home_settings.root / 'reports/dashboard-snapshots/evening-outcomes.json'
    history.parent.mkdir(parents=True, exist_ok=True)
    def previous(d):
        session = d - timedelta(days=1)
        return dict(session=str(session), complete=True, misses=0, first_green_at=f'{session}T20:10:00+08:00',
                    delivery_versions=versions, all_frozen_at=f'{session}T20:00:00+08:00',
                    delivered_at=f'{session}T20:10:00+08:00', minutes=70, delivery_minutes=80)
    rows = {str(target - timedelta(days=i)): previous(target - timedelta(days=i)) for i in range(366)}
    for key, row in rows.items():
        if key != str(target):
            row['delivery_versions'] = [[account, 12345, 23456] for account, *_ in versions]
            for field in ('delivered_at', 'all_frozen_at', 'first_green_at'):
                row[field] = row[field].replace('+08:00', '.123456+08:00')
    history.write_text(json.dumps(rows, separators=(',', ':')))
    assert history.stat().st_size > 131072
    calendar = [{'date': str(day + timedelta(days=i)), 'is_trading_day': '1'} for i in range(-2, 4)]
    raw = {'evenings': {str(target): {'session': str(day), 'started_at': f'{day}T19:00:00+08:00',
            'deliveries': {'cap': {'versions': versions, 'sealed_at': f'{day}T20:06:00+08:00',
                                   'verified_at': f'{day}T20:07:00+08:00'}}}}}
    def sample(_):
        return project_status(home_settings, now=f'{day}T21:00:00+08:00', facts=accounts,
                              journal=raw, calendar=calendar)
    value = sample(None)['evening']
    assert value['target'] == str(target) and value['first_green_at'] == green
    assert value['delivered_at'] is None  # Historical summaries lack an independent scope-bound observation.
    assert value['statistics']['samples'] == 366 and value['statistics']['p90'] == 70
    assert refresh_dashboard(home_settings, builder=sample)['state'] == 'DASHBOARD_PUBLISHED'
    assert read_outcomes(history)[str(target)]['first_green_at'] == green
    # The next target can age out one prior target without carrying over its ready event.
    later = dict(sample(None), sampled_at=f'{target}T21:00:00+08:00')
    later['evening'] = {**later['evening'], 'session': str(target), 'target': str(target + timedelta(days=1)),
                        'first_green_at': None, 'delivered_at': None}
    assert refresh_dashboard(home_settings, builder=lambda _: later)['state'] == 'DASHBOARD_PUBLISHED'
    saved = read_outcomes(history)
    assert len(saved) == 366 and min(rows) not in saved and saved[max(saved)]['first_green_at'] is None
    # On the first refresh for an unrecorded but completed target, the rolling
    # statistics use exactly the same 366-day population as the subsequent refresh.
    previous_only = {str(target - timedelta(days=i)): previous(target - timedelta(days=i))
                     for i in range(1, 367)}
    history.write_text(json.dumps(previous_only))
    counts = sample(None)['evening']['statistics']
    assert counts['nights'] == counts['samples'] == 366
    history.write_text('invalid archive')
    damaged = sample(None)
    assert damaged['evening']['statistics']['history_unavailable']
    assert '历史汇总暂不可读' in render_home(damaged)
    damaged['sampled_at'] = f'{target}T22:00:00+08:00'
    result = refresh_dashboard(home_settings, builder=lambda _: damaged)
    assert result['history_issue'] == 'EVENING_OUTCOMES_UNAVAILABLE'
    assert history.read_text() == 'invalid archive'


def test_live_delivery_verification_is_bound_to_its_process_run_and_open_stage(settings):
    import json
    now = '2028-01-04T20:10:00+08:00'
    journal = journal_at(now)
    identity = 'a' * 32
    backup = 'daily-workflow-' + 'b' * 64
    run = journal['current']
    journal['runs'][run]['attempts'][-1]['metadata']['invocation'] = ['2028-01-04', identity]
    journal['evenings'] = {'2028-01-03': {'deliveries': {backup: {}}}}
    folder = settings.root / 'logs/runtime/2028-01-04'
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (identity + '.jsonl')
    event = {'invocation_id': identity, 'recorded_at': now, 'task':'workflow',
             'run_id':run, 'backup_id':backup, 'stage':'backup.verify_delivery', 'event':'STAGE_START'}
    def emit(*events):
        path.write_text(''.join(json.dumps(row) + '\n' for row in events))
    emit(event, {**event, 'run_id':'old', 'event':'STAGE_END'})
    observed = project_status(settings, now=now, journal=journal)['current_run']
    assert observed['phase'] == 'backup_delivery_verification' and observed['backup_id'] == backup
    assert observed['label'] == '正在复验已封口备份 · 2028-01-03 · ' + backup[-12:]
    assert observed['phase_started_at'] == now
    assert observed['backup_target'] == '2028-01-03'
    journal['evenings']['2028-01-02'] = {'deliveries': {backup: {}}}
    assert project_status(settings, now=now, journal=journal)['current_run']['backup_target'] is None
    emit(event, {**event, 'event':'STAGE_END'})
    assert project_status(settings, now=now, journal=journal)['current_run']['phase'] is None
    emit(event)
    dead = project_status(settings, now=now, journal=journal, process_probe=lambda pid: {'state':'DEAD'})
    assert dead['current_run']['state'] == 'INTERRUPTED' and not dead['current_run']['phase']


def test_witness_requires_current_generation_and_fresh_sampling_after_obligations(settings):
    import uuid

    from china_stock_sim.scheduler.status import _completion_witness
    now = datetime.fromisoformat(TODAY+'T21:00:00+08:00')
    required = now - timedelta(minutes=1)
    versions = sorted([[a, 2, 3] for a in ('S1','S1-LT','LLM','S4')])
    generation = 'a'*64
    file = settings.root/'logs/shutdown-indicator/witnesses'/(generation+'.json')
    file.parent.mkdir(parents=True)
    item = dict(schema_version=1, financial_write=False, test_instance=False, business_session=TODAY,
                target_session=NEXT, observed_at=now.isoformat(), sampled_at=(now-timedelta(seconds=2)).isoformat(),
                expires_at=(now+timedelta(seconds=60)).isoformat(), display_state='READY', scope_verified=True,
                primary_state='READY', strategy_four={'account_id':'S4','ready':True},
                accounts=[{'account_id':a.id,'ready':True} for a in settings.accounts],
                delivery_versions=versions, delivery_generation=generation, process_instance=str(uuid.uuid4()),pid=42)
    def check(**changes):
        file.write_text(json.dumps({**item,**changes}))
        return _completion_witness(settings,generation,versions,TODAY,NEXT,now,required,'S4')
    assert check()['delivery_generation'] == generation
    assert not check(delivery_generation='b'*64)
    assert not check(sampled_at=(required-timedelta(microseconds=1)).isoformat())
    assert not check(test_instance=True)
    assert not check(delivery_versions=versions[:-1])


@pytest.mark.parametrize('fault,expected', [
    (None, 'CURRENT'), ('old_rules', 'RULES_CHANGED'), ('rules_absent','RULES_UNCONFIRMED'),
    ('wrong_id', 'RECEIPT_UNCONFIRMED'), ('changed_manifest', 'SEAL_UNCONFIRMED'),
    ('different_file_id','SEAL_UNCONFIRMED'),('unknown_versions','RECEIPT_UNCONFIRMED'),
    ('unregistered','RECEIPT_UNCONFIRMED'),('future','RECEIPT_UNCONFIRMED'),
    ('not_sealed','UNSEALED'),('missing_file','SEAL_UNCONFIRMED'), ('wait','PENDING'),
])
def test_restore_observation_binds_current_rules_date_identity_file_and_registered_revision(tmp_path,fault,expected):
    import hashlib

    from china_stock_sim.scheduler.status import _capture_observation
    bid='daily-workflow-'+'1'*64
    directory=tmp_path/'data/backups/ledger'/bid
    directory.mkdir(parents=True)
    file=directory/'manifest.json'
    file.write_text(json.dumps({'backup_id':bid,'state':'COMPLETE'}))
    ref=hashlib.sha256(file.read_bytes()).hexdigest()
    versions=[['S4',4,7]]
    time=TODAY+'T20:04:00+08:00'
    checked=TODAY+'T20:06:00+08:00'
    now=datetime.fromisoformat(TODAY+'T21:15:00+08:00')
    receipt={'state':'READY','backup_id':bid,'manifest_sha256':ref,'checked_at':checked,
             'verification_rules_digest':'a'*64}
    cap={'versions':versions,'seal_confirmed_at':TODAY+'T20:01:00+08:00','verified_at':time,
         'verification_receipt':receipt}
    expectation={'versions':versions}
    rules='a'*64
    if fault == 'old_rules':
        rules='b'*64
    if fault == 'rules_absent':
        rules=None
    if fault == 'wrong_id':
        receipt['backup_id']='another'
    if fault == 'changed_manifest':
        file.write_text(json.dumps({'backup_id':bid,'state':'COMPLETE','different':1}))
    if fault == 'different_file_id':
        file.write_text(json.dumps({'backup_id':'different','state':'COMPLETE'}))
    if fault == 'unknown_versions':
        expectation={'versions':[['S4',5,9]]}
    if fault == 'unregistered':
        expectation=None
    if fault == 'future':
        receipt['checked_at']=NEXT+'T01:00:00+08:00'
    if fault == 'not_sealed':
        cap.pop('seal_confirmed_at')
    if fault == 'missing_file':
        file.unlink()
    if fault == 'wait':
        receipt['state']='WAITING'
    value=_capture_observation(tmp_path,bid,cap,expectation,rules,now)
    assert value['verification_state']==expected and value['historical_verified_at']==time
    assert value['current_verified_at']==(checked if expected=='CURRENT' else None)


def test_old_published_snapshot_cannot_claim_current_backup_receipt(home_settings):
    home_settings.raw['strategy_four'] = {'enabled': True, 'account_id':'S4'}
    facts=account_facts()
    add_strategy_four(facts)
    sample=TODAY+'T20:00:00+08:00'
    journal=journal_at(sample,[{'phase':'backup','state':'RUNNING'}])
    value=project_status(home_settings,facts=facts,now=sample,journal=journal)
    value['evening'].update(deliveries=[{'backup_id':'old','versions':[],'verified_at':TODAY+'T19:00:00+08:00'}],
                            backup_counts={'total':1,'verified':1,'unsealed':0})
    for scope in ('local','cloud'):
        visible=render_home(value,scope=scope).split('<script')[0]
        assert '现行复验总数待核' in visible
        assert '历史首次验证' in visible and '可变行情索引需单独恢复' in visible
        assert '1 份经当前规则复验' not in visible


def test_sealed_intermediate_can_await_extra_verification_after_valid_final_delivery(home_settings,monkeypatch):
    import hashlib

    from china_stock_sim.application import workflow_observation
    from china_stock_sim.common import validator_sources
    from china_stock_sim.common.policies import policy_digest
    from china_stock_sim.scheduler import status

    home_settings.raw['strategy_four']={'enabled':True,'account_id':'S4'}
    facts=account_facts()
    add_strategy_four(facts)
    finished=TODAY+'T20:15:00+08:00'
    checked=TODAY+'T21:40:00+08:00'
    native=TODAY+'T22:00:00+08:00'
    for a in facts['accounts']:
        a['sessions'][NEXT]['plan']={'target_session':NEXT,'status':'EMPTY','frozen_at':finished,'order_count':0}
        a['report_confirmed_at']=TODAY+'T21:00:00+08:00'
    versions=sorted([[a['account_id'],2,4] for a in facts['accounts']])
    mid_versions=[[ac,r,v-1] for ac,r,v in versions]
    day={'session':TODAY,'started_at':TODAY+'T19:00:00+08:00','expected_captures':{},'deliveries':{}}
    mid,final=['daily-workflow-'+c*64 for c in ('a','b')]
    for item,recorded,rules in ((mid,mid_versions,'older'),(final,versions,policy_digest(validator_sources.sealed_rules()))):
        folder=home_settings.root/'data/backups/ledger'/item
        folder.mkdir(parents=True)
        data=json.dumps({'backup_id':item,'state':'COMPLETE'}).encode()
        (folder/'manifest.json').write_bytes(data)
        day['expected_captures'][item]={'versions':recorded}
        day['deliveries'][item]={'versions':recorded,'sealed_at':TODAY+'T21:20:00+08:00','verified_at':checked,
                                'verification_receipt':{'backup_id':item,'state':'READY','checked_at':checked,
                                                        'manifest_sha256':hashlib.sha256(data).hexdigest(),
                                                        'verification_rules_digest':rules}}
    proof={'complete':True,'coverage_complete':True,'delivery_versions':versions,'ready_after':checked,'generation':'c'*64}
    monkeypatch.setattr(workflow_observation,'delivery_evidence',lambda *_:dict(proof))
    monkeypatch.setattr(status,'_completion_witness',lambda *_:{'observed_at':native})
    def sample():
        return project_status(home_settings,now=TODAY+'T23:00:00+08:00',facts=facts,
                              journal={'evenings':{NEXT:day}})['evening']
    yes=sample()
    assert yes['backup_counts']['verified']==1 and yes['backup_counts']['historical_pending']==1
    assert yes['delivery_evidence']['complete'] and yes['delivered_at']==native
    assert yes['backup_counts']['on_demand'] == 0
    (home_settings.root/'data/backups/ledger'/mid/'ledger.sqlite3').write_bytes(b'db')
    day['deliveries'][mid]['verification_receipt']['verification_rules_digest'] = policy_digest('previous')
    assert sample()['backup_counts']['on_demand'] == 1
    (home_settings.root/'data/backups/ledger'/mid/'manifest.json').write_bytes(b'wrong')
    bad=sample()
    assert bad['backup_counts']['unsealed']==1 and bad['delivered_at'] is None


@pytest.mark.parametrize('attested', [False, True])
def test_dashboard_passes_selected_final_receipt_to_native_and_history(home_settings, attested):
    from pathlib import Path

    from china_stock_sim.scheduler.dashboard import refresh_dashboard

    config = Path(__file__).resolve().parents[1] / 'configs/dashboard.toml'
    (home_settings.root / 'configs/dashboard.toml').write_bytes(config.read_bytes())
    value = project_status(home_settings, facts=account_facts(), now=TODAY + 'T23:00:00+08:00')
    evening = value['evening']
    evening.update(target=NEXT, session=TODAY, all_frozen_at=TODAY + 'T20:00:00+08:00')
    evidence = {'complete': True, 'coverage_complete': True}
    identity = 'daily-workflow-' + 'e' * 64
    receipt = {'state': 'READY', 'backup_id': identity, 'manifest_sha256': 'c' * 64,
               'verification_rules_digest': 'b' * 64, 'checked_at': TODAY + 'T21:00:00+08:00'}
    if attested:
        evidence.update(verified_capture_id=identity, verified_capture_receipt=receipt)
    evening['delivery_evidence'] = evidence
    assert refresh_dashboard(home_settings, builder=lambda _:value)['state'] == 'DASHBOARD_PUBLISHED'
    snapshots = home_settings.root / 'reports/dashboard-snapshots'
    context = json.loads((snapshots / 'native-delivery-context.json').read_text())
    history = json.loads((snapshots / 'evening-outcomes.json').read_text())[NEXT]['delivery_evidence']
    for projection in (context, history):
        assert projection['verified_capture_id'] == (identity if attested else None)
        assert projection['verified_capture_receipt'] == (receipt if attested else None)


def test_exit_two_explanation_requires_same_physical_end_and_all_budget_waits():
    from china_stock_sim.scheduler.status import _previous_work_limit

    when = datetime.fromisoformat(TODAY + 'T20:00:00+08:00')
    previous = {'id': 'a' * 32, 'run_id': 'run-1', 'exit_code': 2, 'outcome': 'WAITING',
                'end': when.isoformat()}
    journal = journal_at(when.isoformat(), state='WAITING')
    attempt = journal['runs']['run-1']['attempts'][0]
    attempt['metadata']['invocation'] = [TODAY, previous['id']]
    result = {'pending_count': 2, 'run_outcome': 'WAITING', 'budget_exhausted': True,
              'pending_steps': [{'reason': 'RUN_BUDGET_EXHAUSTED'}] * 2}
    attempt['result'] = result
    for changes, other_result, expected in [
        ({}, {}, True), ({'id': 'b' * 32}, {}, False), ({'exit_code': 1}, {}, False),
        ({'end': (when + timedelta(seconds=1)).isoformat()}, {}, False),
        ({}, {'pending_count': 1}, False), ({}, {'budget_exhausted': False}, False),
        ({}, {'pending_steps': [{'reason': 'RUN_BUDGET_EXHAUSTED'}, {'reason': 'SOURCE_ERROR'}]}, False),
    ]:
        observed = {**previous, **changes}
        attempt['result'] = {**result, **other_result}
        _previous_work_limit(observed, journal, when)
        assert bool(observed.get('budget_exhausted')) == expected
        if expected:
            assert observed['pending_count'] == 2


def test_home_distinguishes_formal_target_from_later_historical_work(home_settings):
    facts = account_facts()
    home_settings.raw['strategy_four'] = {'enabled': True, 'account_id': 'S4'}
    add_strategy_four(facts)
    status = project_status(home_settings, facts=facts)
    evening = status['evening']
    assert evening['frozen'] == 4
    evidence = {'complete': True, 'coverage_complete': True, 'generation': 'a' * 64,
                'delivery_versions': sorted([[r['account_id'], 2, 4] for r in evening['accounts']]),
                'session': evening['session'], 'target_session': evening['target'],
                'pending_count': 0, 'run_outcome': 'COMPLETE'}
    stamp = '2026-11-02T02:34:27+08:00'
    evening.update(delivery_evidence=evidence, delivered_at=stamp, completion_end=stamp,
                   delivery_generation=evidence['generation'], delivery_versions=evidence['delivery_versions'])
    status['current_run'].update(state='RUNNING', identity_verified=True,
                                 phase='backup_delivery_verification', backup_target=PREVIOUS)
    assert '本期已交付' in render_home(status)
    assert '正在复验历史归档（' + PREVIOUS + '）' in render_home(status)
    status['current_run']['backup_target'] = evening['target']
    assert '正在复验本期恢复点' in render_home(status)
    for field, wrong in [('complete', False), ('generation', 'b' * 64),
                         ('target_session', NEXT), ('pending_count', 1), ('delivery_versions', [])]:
        evening['delivery_evidence'] = {**evidence, field: wrong}
        assert '本期已交付' not in render_home(status)


def test_home_explains_only_a_matching_completed_archive_handoff(home_settings):
    status = project_status(home_settings)
    when = datetime.fromisoformat(status['sampled_at'])
    start = (when - timedelta(minutes=10)).isoformat()
    end = (when - timedelta(minutes=1)).isoformat()
    receipt = {'id': 'a' * 32, 'run_id': 'b' * 32, 'state': 'PARTIAL', 'exit_code': 2,
               'outcome': 'SAFE_HANDOFF', 'reason': 'ARCHIVE_DELIVERY_VERIFICATION_PENDING',
               'start': start, 'end': end}
    workflow = status['service_receipts']['workflow'] = {}
    runtime = status['scheduler']['workflow']['runtime'] = {'last_exit_code': 2}
    expected = '上轮已保存归档复验进度，剩余恢复点由下轮续办'
    for changes, current, visible in [
        ({}, None, True), ({}, {'id': 'c' * 32, 'start': when.isoformat()}, True),
        ({'outcome': 'FAILED_STEP'}, None, False), ({'outcome': 'WAITING'}, None, False),
        ({'state': 'FAILED'}, None, False), ({'reason': 'EVIDENCE_CORRUPT'}, None, False),
        ({'end': None}, None, False), ({'run_id': None}, None, False),
        ({'end': (when + timedelta(hours=1)).isoformat()}, None, False),
        ({}, {'id': receipt['id'], 'start': when.isoformat()}, False),
        ({}, {'id': 'c' * 32, 'start': start}, False),
    ]:
        workflow.update(previous={**receipt, **changes}, current=current)
        page = render_home(status)
        assert (expected in page) is visible
        if visible:
            assert '实际退出码 2' in page and 'SAFE_HANDOFF' in page and receipt['reason'] in page
    workflow.update(previous=receipt, current=None)
    runtime['last_exit_code'] = 1
    assert expected not in render_home(status)


def _native_snapshot(now, **changed):
    return {'pid': 321, 'process_instance': 'AA00BB11-CC22-DD33-EE44-FF5566778899', 'schema_version': 1,
            'observed_at': (now - timedelta(seconds=16)).isoformat(),
            'sampled_at': (now - timedelta(seconds=17)).isoformat(),
            'expires_at': (now + timedelta(seconds=73)).isoformat(),
            'business_session': TODAY, 'target_session': NEXT, 'test_instance': False,
            'financial_write': False, 'display_state': 'UNKNOWN', 'label': '待晚间', **changed}


def _mock_native_job(settings, monkeypatch, *, pid=321, state='running', code=0, program=None, timeout=False):
    import subprocess
    from types import SimpleNamespace

    from china_stock_sim.desktop.indicator import render
    from china_stock_sim.scheduler import launchd

    job = render(settings.root)
    binary = program or job['plist']['ProgramArguments'][0]

    def read(arguments, runner):
        assert arguments[0] == 'print' and arguments[1].endswith('/' + job['label'])
        if timeout:
            raise subprocess.TimeoutExpired(arguments, 15)
        return SimpleNamespace(returncode=code, stdout=f'state = {state}\nprogram = {binary}\npid = {pid}\n')

    monkeypatch.setattr(launchd, '_command', read)


def test_daytime_page_uses_prior_valid_native_even_if_same_process_publishes_during_collection(
        home_settings, monkeypatch):
    from china_stock_sim.scheduler import status

    now = datetime.fromisoformat(TODAY + 'T09:02:05.886681+08:00')
    path = home_settings.root / 'logs/shutdown-indicator/latest.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    home_settings.raw['strategy_four'] = {'enabled': True, 'account_id': 'S4'}
    facts = account_facts()
    add_strategy_four(facts)
    before = _native_snapshot(now)
    after = {**before, 'sampled_at': (now + timedelta(seconds=13)).isoformat(),
             'observed_at': (now + timedelta(seconds=14)).isoformat()}
    path.write_text(json.dumps(before))
    original = status.plan_schedule

    def while_reading(*args, **kwargs):
        path.write_text(json.dumps(after))
        return original(*args, **kwargs)

    monkeypatch.setattr(status, 'plan_schedule', while_reading)
    _mock_native_job(home_settings, monkeypatch)
    row = project_status(home_settings, now=now.isoformat(), facts=facts)
    live = row['native_current']
    assert live and live['state'] == 'DAYTIME' and live['fresh']
    assert (live['session'], live['target_session']) == (TODAY, NEXT)
    assert live['observed_at'] == before['observed_at']
    # The latest financial target and its wall/net endpoints remain separate.
    evening = row['evening']
    assert (evening['session'], evening['target']) == (PREVIOUS, TODAY)
    assert evening.get('first_financial_end') is None and not evening['net_timing']['delivery_complete']
    for scope in ('local', 'cloud'):
        page = render_home(row, scope=scope)
        assert '本机检查 待晚间' in page
        assert '本机检查对应账务日 ' + TODAY + ' / 计划日 ' + NEXT in page


@pytest.mark.parametrize('bad', [
    'missing', 'future_observation', 'future_sample', 'expired', 'too_long', 'wrong_target',
    'different_pid', 'different_instance', 'not_loaded', 'wrong_program', 'invalid_clock', 'query_timeout', 'unknown_owner',
    'unsigned_instance', 'test_process', 'financial_writer', 'stopped_owner', 'issue_instead_of_daytime',
])
def test_native_sample_never_replaces_invalid_or_other_process_with_old_daytime(home_settings, monkeypatch, bad):
    from china_stock_sim.scheduler import status

    now = datetime.fromisoformat(TODAY + 'T09:02:05+08:00')
    event = _native_snapshot(now)
    current = dict(event)
    job = {}
    issue = None
    fields = {'future_observation': ('observed_at', (now + timedelta(seconds=1)).isoformat()),
              'future_sample': ('sampled_at', (now + timedelta(seconds=1)).isoformat()),
              'expired': ('expires_at', now.isoformat()), 'too_long': ('expires_at', (now + timedelta(minutes=5)).isoformat()),
              'wrong_target': ('target_session', TODAY), 'invalid_clock': ('observed_at', 'unknown'),
              'unsigned_instance': ('process_instance', 'invalid'), 'test_process': ('test_instance', True),
              'financial_writer': ('financial_write', True)}
    if bad == 'missing':
        event = None
    elif bad in fields:
        key, value = fields[bad]
        event[key] = value
    elif bad == 'different_pid':
        job['pid'], issue = event['pid'] + 1, 'NATIVE_PROCESS_MISMATCH'
    elif bad == 'different_instance':
        current['process_instance'] = '01020304-2222-3333-4444-123456789012'
        issue = 'NATIVE_PROCESS_MISMATCH'
    elif bad == 'not_loaded':
        job['code'], issue = 113, 'NATIVE_PROCESS_NOT_LOADED'
    elif bad == 'wrong_program':
        job['program'], issue = '/different/app', 'NATIVE_PROGRAM_MISMATCH'
    elif bad == 'query_timeout':
        job['timeout'], issue = True, 'NATIVE_OWNER_QUERY_TIMEOUT'
    elif bad == 'unknown_owner':
        job['code'], issue = 1, 'NATIVE_OWNER_UNAVAILABLE'
    elif bad == 'stopped_owner':
        job['state'], issue = 'not running', 'NATIVE_PROCESS_MISMATCH'
    else:
        event['issue'], event['label'] = 'INPUT_CHANGED_DURING_PROBE', '待核查'
    _mock_native_job(home_settings, monkeypatch, **job)
    monkeypatch.setattr(status, 'capture_native_sample', lambda root: current)
    actual = status._current_native_sample(home_settings, event, {
        'daytime': True, 'business_session': TODAY, 'target_session': NEXT}, now)
    if issue:
        assert actual['state'] == 'UNKNOWN' and actual['fresh'] is False and actual['reason'] == issue
    elif bad == 'issue_instead_of_daytime':
        assert actual['state'] == 'UNKNOWN'
    else:
        assert actual is None


def test_preloaded_night_native_keeps_actual_four_accounts_and_lease(home_settings, monkeypatch):
    from china_stock_sim.scheduler import status

    now = datetime.fromisoformat(TODAY + 'T21:16:03+08:00')
    home_settings.raw['strategy_four'] = {'enabled': True, 'account_id': 'S4'}
    event = _native_snapshot(now, display_state='READY', primary_state='READY', label='可关机',
                             accounts=[{'account_id': a.id, 'ready': True} for a in home_settings.accounts],
                             strategy_four={'account_id': 'S4', 'ready': True})
    window = {'daytime': False, 'business_session': TODAY, 'target_session': NEXT}
    _mock_native_job(home_settings, monkeypatch)
    monkeypatch.setattr(status, 'capture_native_sample', lambda root: event)
    assert status._current_native_sample(home_settings, event, window, now)['state'] == 'READY'
    event['strategy_four']['ready'] = False
    assert status._current_native_sample(home_settings, event, window, now) is None


@pytest.mark.parametrize('bad', ['symlink', 'fifo', 'oversized', 'invalid_json', 'not_an_event'])
def test_native_sample_is_a_bounded_regular_local_file(tmp_path, bad):
    import os

    from china_stock_sim.scheduler.status import capture_native_sample

    path = tmp_path / 'logs/shutdown-indicator/latest.json'
    path.parent.mkdir(parents=True)
    if bad == 'symlink':
        other = tmp_path / 'elsewhere.json'
        other.write_text('{"pid":1}')
        path.symlink_to(other)
    elif bad == 'fifo':
        os.mkfifo(path)
    else:
        path.write_bytes({'oversized': b'{' + b' ' * (256 * 1024) + b'}',
                          'invalid_json': b'{', 'not_an_event': b'[]'}[bad])
    assert capture_native_sample(tmp_path) is None


def test_shutdown_readback_separates_historical_delivery_and_current_unknown(home_settings):
    home_settings.raw['strategy_four'] = {'enabled': True, 'account_id': 'S4'}
    facts = account_facts()
    add_strategy_four(facts)
    view = project_status(home_settings, facts=facts, now='2026-11-02T21:40:00+08:00')
    view['evening']['previously_delivered_at'] = '2026-11-02T20:45:00+08:00'
    view['native_current'] = {'state': 'UNKNOWN', 'fresh': True, 'reason_codes': ['JOURNAL_AFTER_SAMPLE'],
                              'observed_at': '2026-11-02T21:39:59+08:00'}
    page = render_home(view)
    assert '本计划日上次正式交付' in page
    assert '流程记录晚于本次采样时刻' in page
    assert '关机待核' in page


@pytest.mark.parametrize('delivered,required,local', [(31, 34, 31), (31, 34, 34), (34, 34, 34), (None, 34, 34)])
def test_cloud_slot_and_report_revisions_are_distinct(home_settings, delivered, required, local):
    facts = account_facts()
    add_strategy_four(facts, report_revision=required, last_rendered_revision=local)
    view = project_status(home_settings, facts=facts)
    slot = '2026-11-02T21:30:00+08:00'
    projection = {'last_success_slot': slot, 'scheduled_for': slot, 'last_success_at': slot,
                  'published_at': slot, 'configured': True,
                  'trading_revisions': {'S4': delivered} if delivered else {}}
    view['publication'] = projection
    for page in [render_home(view), render_home(view, scope='cloud', cloud_publication=projection)]:
        assert f'S4 · 应交 {required} · 本机交易页 {local} · 云端包 {delivered or "待核"}' in page
        assert '时槽' in page


def test_sleep_deferral_is_local_and_preserves_previous_failure(home_settings):
    view = project_status(home_settings, facts=account_facts())
    slot = '2026-11-02T21:30:00+08:00'
    view['publication'] = {
        'configured': True, 'enabled': True, 'state': 'WAITING_WAKE', 'scheduled_for': slot,
        'outstanding_slot': slot, 'last_error': 'TRANSFER_FAILED',
    }
    local = render_home(view)
    assert '暂缓上传' in local and '已到待补时槽' in local and '最近一次同步未成功' in local
    assert '暂缓上传' not in render_home(view, scope='cloud', cloud_publication={'scheduled_for': slot})


def test_live_weekly_drill_is_not_daily_delivery(settings):
    now = '2028-01-04T20:10:00+08:00'
    journal = journal_at(now)
    attempt = journal['runs'][journal['current']]['attempts'][-1]
    step = {'step_id': 'backup-weekly:2028-W01', 'state': 'RUNNING', 'recorded_at': now}
    attempt['steps'] = [step]
    def sample():
        return project_status(settings, now=now, journal=journal)['current_run']
    current = sample()
    assert current['phase'] == 'backup_weekly' and '周检与恢复演练' in current['label']
    assert 'backup_target' not in current
    step['state'] = 'COMPLETE'
    assert sample()['phase'] is None
    step.update(state='RUNNING', step_id='backup-weekly:2027-W52')
    assert sample()['phase'] is None
