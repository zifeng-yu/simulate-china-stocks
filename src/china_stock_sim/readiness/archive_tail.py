"""Recognize only a live, checkpointable audit of a sealed, intermediate obligation."""

import re

from china_stock_sim.common.fees import aware_time
from china_stock_sim.scheduler.state import final_capture_candidates
from china_stock_sim.scheduler.status import _invocation_events

PARTS = {'backup.verify.' + part for part in ('core', 'members', 'strategy', 'closure', 'final')}


def optional_verification(settings, raw, attempt, latest, day, target, now):
    meta = attempt['metadata']
    if (meta.get('business_session') != day or meta.get('target_session') != target
            or latest.get('session') != day or latest.get('target_session') != target
            or latest.get('phase') not in {'backup', 'report_plan', 'plan', 'strategy_four', 'calendar'}
            or latest.get('state') not in {'COMPLETE', 'SKIPPED'}):
        return None
    states = {(row.get('phase'), row.get('account_id'), row.get('session'), row.get('target_session')): row.get('state')
              for row in attempt.get('phases', [])}
    if 'RUNNING' in states.values():
        return None
    start = aware_time(attempt['started_at'])
    last_phase = aware_time(latest['recorded_at'])
    scope = raw.get('evenings', {}).get(target, {})
    necessary = scope.get('last_necessary_run') or {}
    generation = necessary.get('delivery_generation')
    if (scope.get('session') != day or necessary.get('session') != day or necessary.get('target_session') != target
            or necessary.get('run_outcome') != 'COMPLETE' or not isinstance(generation, str)
            or not re.fullmatch('[a-f0-9]{64}', generation)):
        return None
    owner = (attempt['pid'], meta['process_birth'])
    active = None
    previous = None
    awaiting_start = None
    for event, when in _invocation_events(settings, meta.get('invocation'), start, now, owner=owner):
        seq = event.get('sequence')
        if (event.get('task') != 'workflow' or event.get('run_id') != raw['current']
                or event.get('session') != day or event.get('target_session') not in (None, target)
                or when < last_phase or type(seq) is not int or (previous is not None and seq != previous - 1)):
            return None
        previous = seq
        stage, kind = event.get('stage'), event.get('event')
        identity = event.get('backup_id')
        if not isinstance(identity, str) or not re.fullmatch('daily-workflow-[a-f0-9]{64}', identity):
            return None
        if stage == 'backup.verify_delivery':
            if (not active or awaiting_start is not None or kind != 'STAGE_START' or event.get('parent_stage_id') is not None
                    or active['parent'] != event.get('stage_id') or active['backup_id'] != identity):
                return None
            expected = scope.get('expected_captures', {}).get(identity, {})
            record = scope.get('deliveries', {}).get(identity, {})
            seal = record.get('sealed_at') or record.get('seal_confirmed_at')
            final_ids = final_capture_candidates(scope)
            if (not seal or aware_time(seal) > when or not record.get('versions')
                    or record['versions'] != expected.get('versions')
                    or necessary.get('verified_capture_id') not in final_ids
                    or identity in final_ids
                    or any(identity in other.get('deliveries', {}) for key, other in raw['evenings'].items() if key != target)):
                return None
            return {**active, 'generation': generation, 'run_id': raw['current']}
        if (stage not in PARTS or kind not in {'STAGE_START', 'STAGE_END'}
                or not isinstance(event.get('parent_stage_id'), str)
                or not re.fullmatch('[a-f0-9]{32}', event['parent_stage_id'])):
            return None
        stage_id = event.get('stage_id')
        if not isinstance(stage_id, str) or not re.fullmatch('[a-f0-9]{32}', stage_id):
            return None
        if active is None:
            if kind != 'STAGE_START':
                return None
            active = {'parent': event['parent_stage_id'], 'sequence': seq, 'backup_id': identity}
        elif active['parent'] != event['parent_stage_id'] or active['backup_id'] != identity:
            return None
        elif awaiting_start is None and kind == 'STAGE_END':
            awaiting_start = (stage, stage_id)
        elif awaiting_start == (stage, stage_id) and kind == 'STAGE_START':
            awaiting_start = None
        else:
            return None
    return None
