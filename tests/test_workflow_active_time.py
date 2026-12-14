from datetime import datetime, timedelta, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest


def test_actual_time_excludes_overlapping_sleep_and_failed_requests_once():
    path = Path(__file__).resolve().parents[1] / "scripts/measure_workflow_active_time.py"
    spec = spec_from_file_location("measure_workflow_active_time", path)
    audit = module_from_spec(spec)
    spec.loader.exec_module(audit)
    start = datetime(2026, 11, 27, tzinfo=timezone.utc)
    def span(left, right):
        return start + timedelta(seconds=left), start + timedelta(seconds=right)
    measured = audit.measure(*span(0, 100),
                             [span(-5, 60), span(55, 70), span(80, 120)],
                             [span(30, 55)], [span(20, 40), span(25, 45), span(65, 85)])
    assert measured == {"active": 45, "sleep": 25, "abnormal_network": 20, "no_workflow": 10}


def test_new_year_receipt_boundaries_and_corrupt_invocations(tmp_path):
    import json

    import pytest

    spec = spec_from_file_location("measure_active_time", Path(__file__).resolve().parents[1]
                                   / "scripts/measure_workflow_active_time.py")
    audit = module_from_spec(spec)
    spec.loader.exec_module(audit)
    left = audit.instant('2027-12-31T23:59:40+08:00')
    right = left + timedelta(minutes=1)
    path = tmp_path / 'logs/runtime/2027-12-31' / ('a' * 32 + '.jsonl')
    path.parent.mkdir(parents=True)
    rows = [dict(event=event, task='workflow', invocation_id=path.stem,
                 sequence=i + 1, recorded_at=(left + timedelta(seconds=s)).isoformat())
            for i, (event, s) in enumerate([('START', 0), ('EVENT', 30), ('END', 60)])]
    def write(values):
        path.write_text(''.join(json.dumps(row) + '\n' for row in values))
    write(rows)
    assert audit.receipts(tmp_path, left + timedelta(seconds=25), right)[0] == [(left, right)]
    for i, change in [(0, {'event': 'EVENT'}), (1, {'invocation_id': 'b' * 32}),
                      (1, {'recorded_at': right.isoformat(), 'dropped_events': 1}),
                      (1, {'recorded_at': (right + timedelta(seconds=1)).isoformat()}),
                      (1, {'sequence': 4}), (2, {'event': 'START'})]:
        bad = rows.copy()
        bad[i] = dict(rows[i], **change)
        write(bad)
        with pytest.raises(ValueError, match='incomplete'):
            audit.receipts(tmp_path, left, right)


def test_four_account_window_requires_same_cycle_and_version_and_all_seals():
    import pytest
    spec = spec_from_file_location("measure_active_time", Path(__file__).resolve().parents[1]
                                   / "scripts/measure_workflow_active_time.py")
    audit = module_from_spec(spec)
    spec.loader.exec_module(audit)
    day, target = '2027-12-31', '2028-01-04'
    def at(time):
        return day + 'T' + time + ':00+08:00'
    versions = [[key, 41, 55] for key in ('S1', 'S2', 'S3', 'S4')]
    cap = dict(versions=versions, sealed_at=at('21:00'), verified_at=at('21:15'))
    earlier = dict(versions=[[key, 40, 51] for key, *_ in versions], sealed_at=at('21:30'))
    row = dict(session=day, due_at=at('18:10'), deliveries={'a': earlier, 'b': cap})
    outcome = dict(session=day, complete=True, misses=0, delivery_versions=versions, all_frozen_at=at('19:00'),
                   first_green_at=at('20:00'), delivered_at=at('21:31'))
    assert audit.delivery_window(target, row, outcome) == (audit.instant(at('18:10')), audit.instant(at('21:31')))
    for bad in [dict(session=target), dict(complete=False), dict(misses=1),
                dict(delivery_versions=earlier['versions']), dict(first_green_at=None),
                dict(delivered_at=at('21:10')), dict(delivery_versions=[versions[0]] * 4)]:
        with pytest.raises(ValueError):
            audit.delivery_window(target, row, {**outcome, **bad})
    earlier.pop('sealed_at')
    with pytest.raises(ValueError, match='sealed_at'):
        audit.delivery_window(target, row, outcome)
    earlier["seal_confirmed_at"] = at("21:30")
    assert audit.delivery_window(target, row, outcome)[1] == audit.instant(at("21:31"))
    earlier["seal_confirmed_at"] = at("21:32")
    with pytest.raises(ValueError, match="after the delivery"):
        audit.delivery_window(target, row, outcome)
    with pytest.raises(ValueError, match="sealed_at"):
        audit.delivery_window(target, {**row, "deliveries": {"a": None}}, outcome)


def test_pruned_invocation_never_certifies_a_shorter_window(tmp_path):
    import json

    import pytest
    spec = spec_from_file_location("measure_active_time", Path(__file__).resolve().parents[1]
                                   / "scripts/measure_workflow_active_time.py")
    audit = module_from_spec(spec)
    spec.loader.exec_module(audit)
    archive = tmp_path / 'data/backups/runtime/2028-01-04'
    archive.mkdir(parents=True)
    (archive / 'proof.manifest.json').write_text(json.dumps(
        {'manifest': {'boundaries': [{'path': 'logs/runtime/2028-01-04/missing.jsonl'}]}}))
    with pytest.raises(ValueError, match='raw invocation receipts incomplete'):
        audit.receipts(tmp_path, audit.instant('2028-01-04T18:10:00+08:00'), audit.instant('2028-01-04T20:00:00+08:00'))


@pytest.mark.parametrize('tail,passed', [('19:40:00.000000',True),('19:40:00.000001',False)])
def test_wall_clock_uses_physical_end_after_valid_native_receipt(tmp_path,monkeypatch,tail,passed):
    import importlib.util
    from types import SimpleNamespace

    from china_stock_sim.application import workflow_delivery_evidence as closure
    from china_stock_sim.common import strategy_four_runtime
    from china_stock_sim.scheduler import status
    path=Path(__file__).resolve().parents[1]/'scripts/measure_workflow_active_time.py'
    spec=importlib.util.spec_from_file_location('wall_audit',path)
    audit=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit)
    day,target='2026-12-01','2026-12-02'

    def at(clock):
        return day + 'T' + clock + '+08:00'

    settings=SimpleNamespace(root=tmp_path,accounts=[SimpleNamespace(id=name) for name in ['A','B','C']])
    monkeypatch.setattr(strategy_four_runtime,'options',lambda _:('D',))
    versions=[[x,1,2] for x in 'ABCD']
    proof={'complete':True,'coverage_complete':True,'generation':'b'*64,'ready_after':at('19:00:00'),
           'delivery_versions':versions,'run_receipt':{'session':day,'target_session':target}}
    witness={'session':day,'target_session':target,'delivery_versions':versions,'delivery_generation':'b'*64,
             'pid':234,'process_instance':'isolated','sampled_at':at('19:01:00'),'observed_at':at('19:01:01'),
             'expires_at':at('19:02:00'),'state':'READY'}
    monkeypatch.setattr(closure,'delivery_evidence',lambda *x:proof)
    monkeypatch.setattr(closure,'necessary_run_end',lambda *x,evidence:at(tail))
    monkeypatch.setattr(status,'_completion_witness',lambda *x:witness)
    row=dict(session=day,delivery_versions=versions,delivery_generation='b'*64,
             delivered_at=witness['observed_at'],native_observation=witness)
    observed=audit.wall_result(settings,target,dict(session=day,due_at=at('18:10:00')),row,
                               now=audit.instant(at('20:00:00')))
    assert observed['state']=='COMPLETE' and observed['within_time_budget'] is passed
    assert observed['through']==audit.instant(at(tail)).isoformat()


def test_calendar_range_preserves_missing_targets_in_denominator(monkeypatch,tmp_path):
    from datetime import date
    from importlib.util import module_from_spec, spec_from_file_location
    from types import SimpleNamespace

    from china_stock_sim.common import strategy_four_runtime
    from china_stock_sim.ledger import monitoring
    from china_stock_sim.market import readiness_calendar
    spec=spec_from_file_location('wall_audit',Path(__file__).resolve().parents[1]/'scripts/measure_workflow_active_time.py')
    audit=module_from_spec(spec)
    spec.loader.exec_module(audit)
    dates=('2026-11-30','2026-12-01','2026-12-02')
    settings=SimpleNamespace(root=tmp_path,accounts=[SimpleNamespace(id=x) for x in 'ABC'],
                             raw={'schedule':{'daily_start':'18:10'}})
    monkeypatch.setattr(readiness_calendar,'read_calendar',lambda *a,**k: SimpleNamespace(data=[
        {'date':day,'is_trading_day':1} for day in dates]))
    monkeypatch.setattr(strategy_four_runtime,'options',lambda _:('D',))
    monkeypatch.setattr(monitoring,'read_runtime_facts',lambda *a:{'state':'READY','accounts':[
        dict(account_id=x,simulation_start_session=dates[0]) for x in 'ABCD']})
    from china_stock_sim.application import workflow_delivery_evidence as closure
    monkeypatch.setattr(closure,'delivery_evidence',lambda *a:{'complete':False,'reason':'NO_FACTS'})
    measured=audit.wall_series(settings,date.fromisoformat(dates[1]),date.fromisoformat(dates[2]),{},
            {dates[1]:{'misses':1}},'scheduled',audit.instant('2026-12-02T15:00:00+08:00'))
    assert measured['expected_targets']==2 and measured['known_missed_or_late']==1
    assert measured['unverified']==1 and measured['within_90_minutes']==0


@pytest.mark.parametrize('case,proven', [
    ('real_chain', True), ('cutoff_only', False), ('future', False), ('registered_late', False),
    ('wrong_target', False), ('other_capture', False), ('forged_digest', False),
    ('single_snapshot', False), ('prior_complete', False), ('unrelated_pause', False),
    ('missing_predeadline_obligation', False), ('wrong_revisions', False), ('malformed_capture', False),
])
def test_historical_capture_must_straddle_cutoff_with_two_bound_originals(tmp_path, monkeypatch, case, proven):
    import hashlib
    import json
    from types import SimpleNamespace

    from china_stock_sim.application import workflow_delivery_evidence as closure
    from china_stock_sim.common import strategy_four_runtime
    from china_stock_sim.market import readiness_calendar
    from china_stock_sim.scheduler.state import WorkflowJournal

    source = Path(__file__).resolve().parents[1] / 'scripts/measure_workflow_active_time.py'
    spec = spec_from_file_location('wall_audit', source)
    audit = module_from_spec(spec)
    spec.loader.exec_module(audit)
    day, target = '2026-12-02', '2026-12-03'
    def at(clock):
        return f'{day}T{clock}:00+08:00'
    settings = SimpleNamespace(root=tmp_path, accounts=[SimpleNamespace(id=x) for x in 'ABC'])
    monkeypatch.setattr(strategy_four_runtime, 'options', lambda _: ('D',))
    monkeypatch.setattr(readiness_calendar, 'read_calendar', lambda *args, **kwargs: SimpleNamespace(
        ready=True, data=[{'date': d, 'is_trading_day': 1} for d in (day, target, '2026-12-04')]))
    monkeypatch.setattr(closure, 'delivery_evidence', lambda *args: {'complete':False, 'reason':'HISTORICAL_MISSING'})
    versions = [[x, 2, 4] for x in 'ABCD']
    identity = closure._capture_id(day, versions)
    capture = tmp_path / 'data/backups/ledger' / identity / 'capture.json'
    capture.parent.mkdir(parents=True)
    capture.write_text(json.dumps({'backup_id':identity,'versions':versions,'created_at':at('19:23')}))
    if case == 'malformed_capture':
        capture.write_text('[]')
    key = 'backup-finish:' + identity
    timestamps = [('19:28', 'WAITING'), ('20:40', 'WAITING')]
    if case == 'prior_complete':
        timestamps.insert(1, ('20:15', 'COMPLETE'))
    if case == 'cutoff_only':
        timestamps[-1] = ('20:30', 'WAITING')
    if case == 'missing_predeadline_obligation':
        timestamps = timestamps[1:]
    ref = None
    for clock, state in timestamps:
        result={'state':state,'backup_id':'other' if case=='other_capture' else identity,
                'reason':'SOURCE_COOLDOWN' if case=='unrelated_pause' else 'BACKUP_ARCHIVE_IN_PROGRESS'}
        record={'kind':'task_history','key':key,'record':{'state':state,'recorded_at':at(clock),'result':result},'previous':ref}
        raw=json.dumps(record).encode()
        digest=hashlib.sha256(raw).hexdigest()
        path=Path('data/state/workflow/history')/(digest+'.json')
        (tmp_path/path).parent.mkdir(parents=True,exist_ok=True)
        (tmp_path/path).write_bytes(raw+b' ' if case=='forged_digest' else raw)
        ref={'sha256':digest,'path':str(path)}
    task={'key':key,'history_count':len(timestamps),'history_ref':ref}
    if case == 'single_snapshot':
        task.pop('history_ref')
    monkeypatch.setattr(WorkflowJournal,'read_current',lambda self:{'tasks':{key:task}})
    row={'captured_at':at('20:35' if case=='registered_late' else '19:25'),
         'versions':versions if case!='wrong_revisions' else [[x,3,4] for x in 'ABCD'], 'sealed_at':at('23:00')}
    result=audit.wall_result(settings,'2026-12-04' if case=='wrong_target' else target,
            {'session':day,'due_at':at('18:10'),'deliveries':{identity:row}}, {}, '19:00',
            audit.instant(at('20:35' if case=='future' else '23:05')))
    assert (result['state'],result['within_time_budget']) == (('KNOWN_LATE',False) if proven else ('UNVERIFIED',None))
    if proven:
        assert result['capture_evidence']['backup_id']==identity
        assert result['capture_evidence']['after_deadline']['at']==at('20:40')


@pytest.mark.parametrize('financial_change', [False, True], ids=['report-redraw', 'financial-revision'])
def test_public_clock_selects_first_original_only_for_same_finances(tmp_path, monkeypatch, financial_change):
    import json
    from types import SimpleNamespace

    from china_stock_sim.application import workflow_delivery_evidence as closure
    from china_stock_sim.common import strategy_four_runtime
    from china_stock_sim.common.policies import policy_digest
    from china_stock_sim.scheduler import delivery_clock

    source = Path(__file__).resolve().parents[1] / 'scripts/measure_workflow_active_time.py'
    spec = spec_from_file_location('public_clock', source)
    audit = module_from_spec(spec)
    spec.loader.exec_module(audit)
    day, target = '2026-12-01', '2026-12-02'
    settings = SimpleNamespace(root=tmp_path, accounts=[SimpleNamespace(id=x) for x in 'ABC'])
    monkeypatch.setattr(strategy_four_runtime, 'options', lambda _: ('D',))

    def at(hour, second=0):
        return f'{day}T{hour:02d}:00:{second:02d}+08:00'

    def bundle(number, revision):
        versions = [[x, revision, revision] for x in 'ABCD']
        manifest = {'report': 'summary-' + str(number)}
        generation = policy_digest([versions, manifest])
        capture = 'daily-workflow-' + str(revision) * 64
        proof = {'state': 'READY', 'backup_id': capture, 'manifest_sha256': str(revision) * 64,
                 'verification_rules_digest': 'c' * 64, 'checked_at': at(19, 0)}
        pid = number + 100
        hour = 18 + number
        ident = str(number) * 32
        run = dict(run_id=ident, session=day, target_session=target, verified_capture_id=capture,
                   capture_generation=policy_digest(versions), delivery_generation=generation,
                   invocation=[day, ident], finished_at=at(hour, 5), run_outcome='COMPLETE')
        evidence = dict(complete=True, coverage_complete=True, generation=generation, ready_after=at(19),
                        pending_count=0, run_outcome='COMPLETE', run_receipt=run, delivery_versions=versions,
                        verified_capture_id=capture, verified_capture_receipt=proof)
        witness = dict(schema_version=1, financial_write=False, test_instance=False, business_session=day,
                       session=day, target_session=target, sampled_at=at(hour, 1), observed_at=at(hour, 2),
                       expires_at=at(hour, 59), display_state='READY', state='READY', scope_verified=True,
                       primary_state='READY', strategy_four={'account_id': 'D', 'ready': True},
                       accounts=[{'account_id': a.id, 'ready': True} for a in settings.accounts],
                       delivery_generation=generation, delivery_versions=versions, pid=pid,
                       process_instance='00000000-0000-0000-0000-' + str(number) * 12)
        native = tmp_path / 'logs/shutdown-indicator/witnesses' / (generation + '.json')
        native.parent.mkdir(parents=True, exist_ok=True)
        native.write_text(json.dumps(witness))
        receipt = tmp_path / 'logs/runtime' / day / (ident + '.jsonl')
        receipt.parent.mkdir(parents=True, exist_ok=True)
        base = dict(task='workflow', invocation_id=ident)
        events = [{**base, 'event': 'START', 'sequence': 1, 'recorded_at': at(hour)},
                  {**base, 'event': 'END', 'sequence': 2, 'recorded_at': at(hour, 5),
                   'exit_code': 0, 'dropped_events': 0, 'result_state': 'COMPLETE',
                   'result': dict(run_id=ident, session=day, target_session=target)}]
        receipt.write_text(''.join(json.dumps(x) + '\n' for x in events))
        delivery_clock.remember_report(tmp_path, generation, json.dumps(manifest).encode())
        return {'delivery_generation': generation, 'delivery_versions': versions, 'delivery_evidence': evidence,
                'native_observation': witness, 'delivered_at': at(hour, 2), 'session': day}

    old = bundle(1, 1)
    current = bundle(2, 2 if financial_change else 1)
    current['historical_delivery'] = old
    comparisons = []

    def certify(_settings, _day, _target, _now, clock_reports):
        versions = current['delivery_versions']
        matched = sorted(generation for generation, report in clock_reports.items()
                         if policy_digest([versions, report]) == generation)
        comparisons.append(matched)
        return {**current['delivery_evidence'], 'clock_comparison': {'matched': matched}}

    monkeypatch.setattr(closure, 'delivery_evidence', certify)
    result = audit.wall_result(settings, target, {'session': day, 'due_at': at(18)}, current,
                               now=audit.instant(at(21)))
    assert bool(comparisons) and (old['delivery_generation'] in comparisons[0]) is not financial_change
    hour = 20 if financial_change else 19
    assert (result['state'], result['delivered_at'], result['through']) == ('COMPLETE', at(hour, 2), at(hour, 5))


def test_archived_public_clock_accepts_only_last_financial_close_of_past_target():
    from copy import deepcopy

    from china_stock_sim.common.policies import policy_digest
    from china_stock_sim.scheduler.state import capture_generation

    spec = spec_from_file_location('public_clock', Path(__file__).resolve().parents[1]
                                   / 'scripts/measure_workflow_active_time.py')
    audit = module_from_spec(spec)
    spec.loader.exec_module(audit)
    day, target = '2026-12-01', '2026-12-02'
    versions = [[name, 1, 2] for name in ('A', 'B', 'C', 'D')]
    identity = 'daily-workflow-' + '1' * 64
    stamp = day + 'T20:00:00+08:00'
    selected = {'backup_id': identity, 'state': 'READY', 'manifest_sha256': '3' * 64,
                'verification_rules_digest': '4' * 64, 'checked_at': stamp}
    scope = {'session': day, 'expected_captures': {identity: {'versions': versions}},
             'deliveries': {identity: {'versions': versions, 'captured_at': stamp, 'sealed_at': stamp,
                                       'verification_receipt': selected}}}
    run = {'session': day, 'target_session': target, 'run_id': 'a' * 32,
           'verified_capture_id': identity, 'capture_generation': capture_generation(scope, identity)}
    scope['last_necessary_run'] = run
    g, guard = '6' * 64, '7' * 64
    proof = dict(complete=True, coverage_complete=True, run_receipt=run, verified_capture_id=identity,
                 verified_capture_receipt=selected, physical_guard=guard, ready_after=stamp, generation=g,
                 physical_attestation=policy_digest([guard, g, stamp]), pending_count=0, run_outcome='COMPLETE')
    saved = dict(delivery_evidence=proof, delivery_generation=g, delivery_versions=versions, session=day)
    past = audit.instant('2026-12-03T08:00:00+08:00')
    still_target = audit.instant('2026-12-02T18:00:00+08:00')
    assert audit._archived_closure(day, target, scope, saved, past)['generation'] == g
    assert audit._archived_closure(day, target, scope, saved, still_target) is None
    changed = deepcopy(scope)
    changed['expected_captures']['later'] = {'versions': versions}
    assert audit._archived_closure(day, target, changed, saved, past) is None
    changed = deepcopy(scope)
    changed['last_necessary_run']['run_id'] = 'b' * 32
    assert audit._archived_closure(day, target, changed, saved, past) is None


def test_unresolved_historical_first_uses_last_close_only_as_upper_bound(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from china_stock_sim.runtime import net_time_history

    spec = spec_from_file_location('public_clock', Path(__file__).resolve().parents[1]
                                   / 'scripts/measure_workflow_active_time.py')
    audit = module_from_spec(spec)
    spec.loader.exec_module(audit)
    wall = dict(state='UNVERIFIED', reason='HISTORICAL_FIRST_ENDPOINT_UNVERIFIED',
                start='2026-12-01T18:10:00+08:00', last_verified_through='2026-12-02T03:30:00+08:00')
    measured = []
    def replay(root, start, end, **kwargs):
        measured.append(end)
        return dict(state='EXACT', lower_seconds=18000, upper_seconds=18000, within_time_budget=False)

    monkeypatch.setattr(net_time_history, 'replay_net', replay)
    row = audit.target_net(SimpleNamespace(root=tmp_path), '2026-12-02', wall,
                           audit.instant('2026-12-03T11:00:00+08:00'), ([], []))
    assert measured == [audit.instant(wall['last_verified_through'])]
    assert row['goal_state'] == 'DELIVERED_NET_EVIDENCE_INSUFFICIENT'
    assert (row['lower_seconds'], row['upper_seconds'], row['within_time_budget']) == (0, 18000, None)
    assert row['last_close_lower_seconds'] == 18000 and row['net_seconds'] is None
