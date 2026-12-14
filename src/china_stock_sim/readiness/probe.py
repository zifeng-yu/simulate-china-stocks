"""Small local observation adapters. Never create locks or call business APIs."""

import fcntl
import json
import os
import sqlite3
import stat
import subprocess
from contextlib import closing
from datetime import datetime, timezone
from time import monotonic

from china_stock_sim.ledger.kernel import digest
from china_stock_sim.readiness.domain import TZ
from china_stock_sim.readiness.writer_owner import MAX_OWNER_BYTES, OWNER_PATH
from china_stock_sim.scheduler.process import probe_process
from china_stock_sim.scheduler.state import WorkflowJournal

MAX_JOURNAL = 8 * 1024 * 1024
SAFE_PHASES = {'report_plan', 'backup'}
SUCCESS = {'COMPLETE', 'READY', 'APPLIED', 'ALREADY_APPLIED', 'FROZEN'}
REUSED = {'FROZEN_PLAN_EXISTS', 'CURRENT_REPORT_ALREADY_PUBLISHED', 'COMPLETE_BACKUP_ALREADY_EXISTS'}


def file_stamp(path):
    try:
        item = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(item.st_mode):
        raise ValueError('unsafe local file')
    return (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns, item.st_ctime_ns)


def _instant(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError('naive time')
    return result.astimezone(TZ)


def _successful(row):
    result = row.get('result', {})
    return (row.get('state') == 'COMPLETE' and result.get('state') in SUCCESS
            and result.get('completion') is not False or row.get('state') == 'SKIPPED'
            and result.get('reason') in REUSED)


class JournalChanged(ValueError):
    """The workflow replaced the journal during this observation."""

    reason_code = 'INPUT_CHANGED_DURING_PROBE'


class JournalAfterSample(JournalChanged):
    """Journal evidence extends beyond the time covered by this sample."""

    reason_code = 'JOURNAL_AFTER_SAMPLE'


def journal_facts(settings, day, target, now, *, extra_account=None):
    path = settings.root / 'data/state/workflow/journal.json'
    stamp = file_stamp(path)
    if stamp is None or stamp[2] > MAX_JOURNAL:
        raise ValueError('journal unavailable')
    raw = WorkflowJournal(settings).read_current()
    if file_stamp(path) != stamp:
        raise JournalChanged('journal changed')
    reviews, phases, checks = {}, [], {}
    last_collection = None
    total = 0
    for run in raw['runs'].values():
        for attempt_index, attempt in enumerate(run.get('attempts', [])):
            starts = {}
            for phase_index, row in enumerate(attempt.get('phases', [])):
                total += 1
                if total > 20000:
                    raise ValueError('journal range')
                if row.get('session') != day or row.get('target_session') != target:
                    continue
                when = _instant(row['recorded_at'])
                if when > now:
                    raise JournalAfterSample('future journal')
                if (extra_account and row.get('account_id') == extra_account and row.get('phase') == 'strategy_four'
                        and row.get('state') != 'RUNNING' and (not last_collection or when >= last_collection[0])):
                    result = row.get('result') or {}
                    last_collection = (when, result.get('collection_reason') or result.get('reason'))
                if row.get('phase') in {'input_review', 'plan'} and row.get('account_id'):
                    key = (row['account_id'], row['phase'])
                    order = (when, _instant(attempt['started_at']), attempt_index, phase_index)
                    if row.get('state') == 'RUNNING':
                        starts[key] = when
                    started = starts.get(key)
                    watermark = (started if started and started <= when and _successful(row) else None)
                    if key not in checks or order > checks[key][0]:
                        checks[key] = (order, watermark)
                    if row.get('state') != 'RUNNING':
                        starts.pop(key, None)
    identities = [spec.id for spec in settings.accounts]
    if extra_account is not None:
        identities.append(extra_account)
    for identity in identities:
        input_review = checks.get((identity, 'input_review'))
        plan_review = checks.get((identity, 'plan'))
        if input_review and plan_review and input_review[1] and plan_review[1]:
            reviews[identity] = min(input_review[1], plan_review[1])
    current = raw.get('runs', {}).get(raw.get('current'))
    attempt = current.get('attempts', [])[-1] if current and current.get('attempts') else None
    value = {'fingerprint': digest(raw), 'stamp': stamp, 'reviews': reviews,
             'state': 'IDLE', 'run_id': raw.get('current'), 'pid': None, 'birth': None, 'phase': None,
             'tail_safe': False}
    if extra_account is not None:
        plan = checks.get((extra_account, 'plan'))
        value['first_target_review'] = plan[1] if plan else None
        if last_collection and last_collection[1] in {'DISCOVERY_COVERAGE_PENDING', 'WAIT_FOR_WINDOW_CAPACITY_OR_SOURCE',
                                                      'TARGET_BUDGET_EXHAUSTED', 'WAIT_FOR_NEW_DISCLOSURE_OR_DATE',
                                                      'DOCUMENT_FIELDS_PENDING', 'MARKET_INPUT_NOT_COMPLETE',
                                                      'SOURCE_COOLDOWN'}:
            value['s4_collection_observation'] = {'reason': last_collection[1], 'at': last_collection[0].isoformat()}
    if attempt is None:
        return value
    if _instant(attempt['started_at']) > now:
        raise JournalAfterSample('future start')
    if attempt.get('state') != 'RUNNING':
        if not attempt.get('finished_at'):
            raise ValueError('unfinished journal')
        if _instant(attempt['finished_at']) > now:
            raise JournalAfterSample('future finish')
        return value
    pid = attempt.get('pid')
    birth = attempt.get('metadata', {}).get('process_birth')
    actual = probe_process(pid)
    value.update(pid=pid, birth=birth)
    if actual.get('state') != 'ALIVE' or not birth or actual.get('birth') != birth:
        return {**value, 'state': 'UNKNOWN'}
    meta = attempt.get('metadata') or {}
    for row in attempt.get('phases', []):
        if _instant(row['recorded_at']) > now:
            raise JournalAfterSample('future phase')
        phases.append(row)
    if not phases:
        return {**value, 'state': 'WORKING'}
    latest = max(enumerate(phases), key=lambda item: (_instant(item[1]['recorded_at']), item[0]))[1]
    # The newest observation must itself be the safe tail. Do not look backward
    # past a later financial/recovery phase, or across runs/PID generations.
    plans = {row.get('account_id'): row for row in phases if row.get('phase') == 'plan'
             and row.get('session') == day and row.get('target_session') == target}
    completed = {identity for identity, row in plans.items() if _successful(row)}
    safe = (latest.get('phase') in SAFE_PHASES and latest.get('session') == day
            and latest.get('target_session') == target
            and latest.get('state') in {'RUNNING', 'COMPLETE', 'SKIPPED'})
    if meta.get('business_session') == day and meta.get('target_session') == target:
        optional = None
        if extra_account and completed >= set(identities):
            from .archive_tail import optional_verification
            try:
                optional = optional_verification(settings, raw, attempt, latest, day, target, now)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
                optional = None
        if optional:
            value['optional_archive'] = optional
            value['archive_target'] = target
        else:
            from china_stock_sim.scheduler.status import active_delivery_verification
            current = {'run_id': raw['current'], 'started_at': attempt['started_at']}
            activity = active_delivery_verification(settings, raw, current, now)
            if activity and activity.get('backup_target'):
                if extra_account:
                    safe = False
                value['archive_target'] = activity['backup_target']
    if extra_account:
        value['primary_tail_safe'] = safe and all(spec.id in completed for spec in settings.accounts)
    return {**value, 'state': 'WORKING', 'phase': latest.get('phase'), 'tail_safe': safe and completed >= set(identities)}


def lock_owner(path, owner):
    """Confirm the published owner FD, not Darwin's unavailable flock type field."""
    try:
        result = subprocess.run(['/usr/sbin/lsof', '-nP', '-FpfDit', '--', str(path)],
                                capture_output=True, text=True, timeout=0.7, check=False,
                                env={'PATH': '/usr/bin:/bin:/usr/sbin', 'LC_ALL': 'C'})
        if result.returncode not in {0, 1} or len(result.stdout) > 32768:
            return None
        owners, records, current, pid = set(), [], {}, None
        for row in result.stdout.splitlines():
            if row.startswith('p'):
                if current:
                    records.append(current)
                    current = {}
                pid = int(row[1:])
            elif row.startswith('f'):
                if current:
                    records.append(current)
                current = {'pid': pid, 'fd': int(row[1:])}
            elif row.startswith('i'):
                current['ino'] = int(row[1:])
            elif row.startswith('D'):
                current['dev'] = int(row[1:], 16)
            elif row.startswith('t'):
                current['type'] = row[1:]
        if current:
            records.append(current)
        matching = [r for r in records if r.get('ino') == owner['lock_ino']
                    and r.get('dev') == owner['lock_dev'] and r.get('type') == 'REG']
        owners = {r['pid'] for r in matching}
        if owners == {owner['pid']} and any(r['fd'] == owner['fd'] for r in matching):
            return owner['pid']
        return None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def lock_fact(path, *, owner=None):
    before = file_stamp(path)
    if before is None:
        return {'state': 'FREE', 'stamp': None, 'owner': None}
    descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    try:
        opened = os.fstat(descriptor)
        if (opened.st_dev, opened.st_ino) != before[:2]:
            raise ValueError('lock replaced')
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            value = {'state': 'HELD', 'owner': None}
        else:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            value = {'state': 'FREE', 'owner': None}
    finally:
        os.close(descriptor)
    if value['state'] == 'HELD' and owner:
        value['owner'] = lock_owner(path, owner)
    if file_stamp(path) != before:
        raise ValueError('lock changed')
    return {**value, 'stamp': before}


def locks(settings):
    path = settings.root / OWNER_PATH
    stamp = file_stamp(path)
    owner = None
    if stamp and stamp[2] <= MAX_OWNER_BYTES:
        try:
            value = json.loads(path.read_bytes())
            if (set(value) == {'schema_version', 'pid', 'process_birth', 'token', 'fd', 'lock_dev', 'lock_ino'}
                    and value['schema_version'] == 1 and isinstance(value['process_birth'], str)
                    and value['process_birth'] and isinstance(value['token'], str) and len(value['token']) == 32
                    and all(type(value[k]) is int and value[k] >= 0
                            for k in ('pid', 'fd', 'lock_dev', 'lock_ino')) and value['pid'] > 0):
                owner = value
        except (OSError, ValueError, TypeError):
            owner = None
    result = {name: lock_fact(settings.root / ('data/state/' + name + '.lock'),
                             owner=owner if name == 'writer' else None)
              for name in ('writer', 'ledger-write', 'market')}
    if file_stamp(path) != stamp:
        raise ValueError('writer owner changed')
    actual = result['writer']['stamp']
    if not owner or not actual or actual[:2] != (owner['lock_dev'], owner['lock_ino']):
        result['writer']['owner'] = None
    result['writer'].update(owner_metadata=owner, owner_stamp=stamp)
    return result


def maintenance(settings):
    path = settings.root / 'data/state/dashboard-maintenance.json'
    stamp = file_stamp(path)
    if stamp is None:
        return {'active': False, 'stamp': None}
    if stamp[2] > 16384:
        raise ValueError('maintenance too large')
    body = json.loads(path.read_bytes())
    if type(body.get('active')) is not bool or file_stamp(path) != stamp:
        raise ValueError('maintenance invalid')
    return {'active': body['active'], 'stamp': stamp}


def market_version(settings, now, *, separate_disclosures=False):
    path = settings.root / 'data/state/market.sqlite3'
    if file_stamp(path) is None:
        raise ValueError('market missing')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.1)) as db:
        deadline = monotonic() + 1.0
        db.set_progress_handler(lambda: int(monotonic() > deadline), 1000)
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        # No payload decoding. MAX(rowid) is the append-only generation; the
        # timestamp is a conservative global freshness barrier, not an economic
        # equivalence assertion. A later successful business review clears it.
        generation = db.execute('SELECT COALESCE(MAX(rowid),0) FROM observations').fetchone()[0]
        cutoff = (now.astimezone(timezone.utc).isoformat(),)
        availability_index = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND tbl_name='observations' "
            "AND name='statement_observation_availability'").fetchone()
        exclude = "kind NOT IN ('disclosure','disclosure_coverage','disclosure_document')"
        if availability_index:
            # One MAX per index seek; aggregating both together scans the entire index.
            query = ('SELECT MAX(available_at) FROM observations INDEXED BY statement_observation_availability '
                     'WHERE available_at<=?')
            latest = db.execute(query, cutoff).fetchone()[0]
            primary = db.execute(query + ' AND ' + exclude, cutoff).fetchone()[0] if separate_disclosures else None
        else:
            extra = ', MAX(CASE WHEN ' + exclude + ' THEN available_at END)' if separate_disclosures else ''
            row = db.execute('SELECT MAX(available_at)' + extra + ' FROM observations '
                             'INDEXED BY observation_lookup WHERE available_at<=?', cutoff).fetchone()
            latest, primary = row[0], row[1] if separate_disclosures else None
        result = {'generation': generation, 'latest_at': _instant(latest) if latest else None}
        if separate_disclosures:
            result['primary_latest_at'] = _instant(primary) if primary else None
        db.rollback()
        return result


def operational(journal, lock_states, maintained):
    if maintained['active']:
        return {'state': 'UNKNOWN', 'reasons': ['MAINTENANCE_ACTIVE']}
    if lock_states['ledger-write']['state'] != 'FREE':
        return {'state': 'WORKING', 'reasons': ['FINANCIAL_WRITER_ACTIVE']}
    if lock_states['market']['state'] != 'FREE':
        return {'state': 'WORKING', 'reasons': ['WORKFLOW_ACTIVE']}
    outer = lock_states['writer']
    metadata = outer.get('owner_metadata') or {}
    if outer['state'] != 'FREE' and not (outer['state'] == 'HELD' and journal['state'] == 'WORKING'
                                        and journal['pid'] and journal['birth']
                                        and outer['owner'] == journal['pid'] and metadata.get('pid') == journal['pid']
                                        and metadata.get('process_birth') == journal['birth']):
        return {'state': 'UNKNOWN', 'reasons': ['WRITER_IDENTITY_UNKNOWN']}
    if journal['state'] == 'UNKNOWN':
        return {'state': 'UNKNOWN', 'reasons': ['WRITER_IDENTITY_UNKNOWN']}
    if journal.get('optional_archive'):
        if outer['state'] != 'HELD':
            return {'state': 'WORKING', 'reasons': ['WORKFLOW_ACTIVE']}
        # The owner and both financial locks passed the checks above. The caller still
        # requires the exact four plans and an independent physical closure plus END.
        return {'state': 'READY', 'reasons': [], 'archive_generation': journal['optional_archive']['generation']}
    if journal['state'] == 'WORKING' and not journal['tail_safe']:
        return {'state': 'WORKING', 'reasons': ['WORKFLOW_ACTIVE']}
    optional = []
    if journal['state'] == 'WORKING':
        optional.append('备份仍进行中' if journal['phase'] == 'backup' else '报告仍在更新')
    return {'state': 'READY', 'reasons': [], 'optional_work': optional}
