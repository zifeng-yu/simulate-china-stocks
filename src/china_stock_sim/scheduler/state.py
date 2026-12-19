"""Durable orchestration attempts; the ledger remains financial authority."""

import hashlib
import json
import marshal
import os
import re
import tempfile
from copy import deepcopy
from decimal import Decimal
from functools import lru_cache

from china_stock_sim.common.fees import aware_time
from china_stock_sim.common.wire import reject_credentials, to_wire
from china_stock_sim.config import local_path

from .planning import evening_due_at
from .workspace import writer_lock

STEP_STATES = {"RUNNING", "COMPLETE", "WAITING", "FAILED", "INTERRUPTED", "SKIPPED"}
FINAL_STATES = (STEP_STATES - {"RUNNING"}) | {"PARTIAL"}
MAX_CHECKED_JOURNAL_BYTES = 8 * 1024 * 1024
PHASES = {'calendar', 'data', 'month_end', 'input_review', 'recovery', 'settlement',
          'entitlements_before', 'execution', 'entitlements_after', 'close',
          'report_daily', 'plan', 'report_plan', 'backup', 'strategy_four'}


def legacy_capture_generation(scope, as_of=None):
    deliveries = scope.get('deliveries', {})
    rows = []
    for key, row in sorted(deliveries.items()):
        verified = row.get('verified_at')
        receipt = row.get('verification_receipt') or {}
        rules = receipt.get('verification_rules_digest')
        if as_of and verified and aware_time(verified) > aware_time(as_of):
            verified, rules = None, None
        elif as_of and receipt.get('checked_at') and aware_time(receipt['checked_at']) > aware_time(as_of):
            historical = row.get('legacy_close_receipt') or {}
            rules = (historical.get('verification_rules_digest') if historical.get('checked_at') and
                     aware_time(historical['checked_at']) <= aware_time(as_of) else None)
        rows.append((key, row.get('versions'), row.get('sealed_at'), row.get('seal_confirmed_at'), verified, rules))
    stamp = [scope.get('expected_captures', {}), rows]
    return hashlib.sha256(json.dumps(stamp, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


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


def final_capture_candidates(scope):
    """Find the declared greatest four-account revision vector; delivery still verifies the actual ledger."""
    expected = scope.get('expected_captures', {})
    if len(expected) <= 1:
        return set(expected)
    vectors = {}
    for key, row in expected.items():
        try:
            versions = {name: (account, report) for name, account, report in row['versions']}
            if not versions or len(versions) != len(row['versions']) or any(
                    type(n) is not int for pair in versions.values() for n in pair):
                return set()
        except (KeyError, TypeError, ValueError):
            return set()
        vectors[key] = versions
    names = next(iter(vectors.values())).keys()
    if any(v.keys() != names for v in vectors.values()):
        return set()
    greatest = {name: tuple(max(v[name][i] for v in vectors.values()) for i in (0, 1)) for name in names}
    return {key for key, versions in vectors.items() if greatest == versions}


def capture_generation(scope, verified_capture_id=None):
    """Bind all capture/seal obligations and only the selected final independent proof."""
    deliveries = scope.get('deliveries', {})
    if verified_capture_id is None:
        final_ids = final_capture_candidates(scope)
        ready = [(row['verification_receipt'].get('checked_at') or '', key)
                 for key, row in deliveries.items() if key in final_ids
                 and (row.get('verification_receipt') or {}).get('state') == 'READY']
        verified_capture_id = min(ready)[1] if ready else None
    receipt = (deliveries.get(verified_capture_id, {}).get('verification_receipt') or {})
    stamp = [scope.get('session'), scope.get('expected_captures', {}), [
        (key, row.get('versions'), row.get('captured_at'), row.get('sealed_at') or row.get('seal_confirmed_at'))
        for key, row in sorted(deliveries.items())], verified_capture_id,
        [receipt.get(field) for field in ('state','backup_id','manifest_sha256','verification_rules_digest','checked_at')]]
    return hashlib.sha256(json.dumps(stamp, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _identity(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 512:
        raise ValueError("流程身份须为不超过512字符的非空字符串")
    return value


def _backup_result_wire(result):
    # The verifier returns fractional wall-clock seconds. Keep their precision
    # in the journal while retaining strict wire validation for all other data.
    progress = (result or {}).get('verification_progress')
    if isinstance(progress, dict):
        progress = dict(progress)
        for key in ('slice_elapsed_seconds', 'slice_overrun_seconds', 'checkpoint_seconds'):
            if isinstance(progress.get(key), float):
                progress[key] = Decimal(str(progress[key]))
        result = {**result, 'verification_progress': progress}
    return to_wire(result or {})


def _time(now):
    return aware_time(now).isoformat()


def _not_backwards(value, timestamp):
    if value.get("updated_at") and aware_time(timestamp) < aware_time(value["updated_at"]):
        raise ValueError("流程时钟早于已有记录，不倒填运行状态")


def _confirmed_finish(tasks, identity, capture, now):
    task = tasks.get('backup-finish:' + identity, {})
    result = task.get('result') or {}
    if (task.get('state') != 'COMPLETE' or result.get('state') != 'COMPLETE'
            or result.get('backup_id') != identity or not task.get('recorded_at')
            or not capture.get('captured_at')):
        return None
    manifest = result.get('manifest')
    if manifest is not None and manifest != f'data/backups/ledger/{identity}/manifest.json':
        return None
    observed = aware_time(task['recorded_at'])
    if aware_time(capture['captured_at']) <= observed <= aware_time(now):
        return task['recorded_at']
    return None


class WorkflowJournal:
    def __init__(self, settings):
        self.settings = settings
        self.path = local_path(settings.root, "data/state/workflow/journal.json")
        self._validated_rows = {}
        self._credential_checked_bytes = None

    def _read_live(self):
        if not self.path.is_file():
            return {"schema_version": 1, "state": "NOT_STARTED", "runs": {},
                    "current": None, "tasks": {}}
        if self.path.stat().st_size > 100_000_000:
            raise ValueError("流程日志超出支持大小，不自动重置")
        payload = self.path.read_bytes()
        value = json.loads(payload.decode('utf-8'))
        if not isinstance(value, dict):
            raise ValueError('流程日志结构无效')
        if value.get('storage_version', 1) not in {1, 2}:
            raise ValueError('流程日志存储版本无效')
        if (type(value.get("schema_version")) is not int
                or value.get("schema_version") != 1
                or not isinstance(value.get("runs"), dict)
                or not isinstance(value.get("tasks"), dict)
                or value.get("state") not in STEP_STATES | {"PARTIAL", "NOT_STARTED"}
                or value.get("current") is not None and value["current"] not in value["runs"]):
            raise ValueError("流程日志结构或版本无效，不自动重置")
        for key, row in value["runs"].items():
            if (not isinstance(row, dict) or row.get("run_id") != key
                    or row.get("state") not in STEP_STATES | {"PARTIAL"}
                    or not isinstance(row.get("attempts"), list) or not row["attempts"]):
                raise ValueError("流程尝试记录损坏，不自动重置")
            for index, attempt in enumerate(row["attempts"], 1):
                if (not isinstance(attempt, dict) or attempt.get("attempt") != index
                        or attempt.get("state") not in STEP_STATES | {"PARTIAL"}
                        or not isinstance(attempt.get("steps"), list)):
                    raise ValueError("流程尝试历史损坏，不自动重置")
                if 'phases' in attempt:
                    if not isinstance(attempt['phases'], list):
                        raise ValueError('流程阶段历史损坏')
                    for phase in attempt['phases']:
                        if (not isinstance(phase, dict) or phase.get('phase') not in PHASES
                                or phase.get('state') not in STEP_STATES
                                or not isinstance(phase.get('result'), dict)):
                            raise ValueError('流程阶段记录损坏')
            if row["attempts"][-1]["state"] != row["state"]:
                raise ValueError("流程最新状态与尝试不一致")
        for key, task in value["tasks"].items():
            if (not isinstance(task, dict) or task.get("key") != key
                    or task.get("state") not in STEP_STATES | {"PARTIAL"}
                    or not isinstance(task.get("history"), list) or not task["history"]):
                raise ValueError("流程任务历史损坏，不自动重置")
        if payload != self._credential_checked_bytes:
            reject_credentials(value)
            self._remember_checked_bytes(payload)
        return value

    def _remember_checked_bytes(self, payload):
        # One exact UTF-8 copy per instance, bounded even for non-ASCII logs.
        # Always reparse and check structure. Only the credential scan is reusable.
        self._credential_checked_bytes = payload if len(payload) <= MAX_CHECKED_JOURNAL_BYTES else None

    def _object_path(self, reference):
        if (not isinstance(reference, dict) or set(reference) != {'path', 'sha256'}
                or not re.fullmatch(r'[0-9a-f]{64}', str(reference.get('sha256', '')))
                or reference['path'] != 'data/state/workflow/history/' + reference['sha256'] + '.json'):
            raise ValueError('流程历史引用无效')
        path = local_path(self.settings.root, reference['path'])
        current = self.settings.root
        for part in reference['path'].split('/'):
            current /= part
            if current.is_symlink():
                raise ValueError('流程历史不接受符号链接')
        return path

    def _put_object(self, value=None, *, raw=None):
        if raw is None:
            reject_credentials(value)
            raw = (json.dumps(to_wire(value), ensure_ascii=False, sort_keys=True,
                              separators=(',', ':')) + '\n').encode()
        identity = hashlib.sha256(raw).hexdigest()
        reference = {'path': 'data/state/workflow/history/' + identity + '.json', 'sha256': identity}
        path = self._object_path(reference)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            if hashlib.sha256(path.read_bytes()).hexdigest() != identity:
                raise ValueError('流程历史原件损坏')
            return reference
        descriptor, temporary = tempfile.mkstemp(prefix='.history-', dir=path.parent)
        try:
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError:
                if hashlib.sha256(path.read_bytes()).hexdigest() != identity:
                    raise ValueError('流程历史原件损坏') from None
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return reference

    def _get_object(self, reference):
        path = self._object_path(reference)
        if not path.is_file() or path.stat().st_size > 100_000_000:
            raise ValueError('流程历史原件缺失或过大')
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != reference['sha256']:
            raise ValueError('流程历史原件摘要不符')
        return json.loads(raw)

    def _task_history(self, task):
        if not task.get('history_ref'):
            return task['history']
        result, seen = [], set()
        reference = task['history_ref']
        while reference is not None:
            if reference['sha256'] in seen or len(seen) >= 1_000_000:
                raise ValueError('流程任务历史循环或超出范围')
            seen.add(reference['sha256'])
            node = self._get_object(reference)
            if node.get('kind') != 'task_history' or node.get('key') != task['key']:
                raise ValueError('流程任务历史身份不符')
            result.append(node['record'])
            reference = node['previous']
        if len(result) != task.get('history_count'):
            raise ValueError('流程任务历史数量不符')
        return list(reversed(result))

    def read(self):
        """Explicit complete audit read, including archived runs and task attempts."""
        value = self._read_live()
        if value.get('storage_version') == 2:
            for key, reference in value.get('run_refs', {}).items():
                if key not in value['runs']:
                    row = self._get_object(reference)
                    if row.get('run_id') != key:
                        raise ValueError('流程历史身份不符')
                    value['runs'][key] = row
            for task in value['tasks'].values():
                task['history'] = self._task_history(task)
        return value

    def read_current(self):
        """Current and recent observations, without expanding archived history."""
        value = self._read_live()
        return {**value, 'run_count': len(set(value['runs']) | set(value.get('run_refs', {}))),
                'task_count': len(value['tasks']), 'history_scope': 'RECENT_RUNTIME_RECORDS',
                'run_refs': {}}

    def summary(self):
        """Bounded read-only display, not a queue of historical waiting tasks."""
        value = self.read_current()
        row = value['runs'].get(value['current'])
        current = None
        if row:
            attempt = row['attempts'][-1]
            current = {key: attempt.get(key) for key in (
                'attempt', 'pid', 'state', 'started_at', 'finished_at')}
            current.update(run_id=row['run_id'], attempt_count=len(row['attempts']),
                           step_count=len(attempt['steps']))
            if attempt['steps']:
                current['last_step'] = {key: attempt['steps'][-1].get(key)
                    for key in ('step_id', 'state', 'recorded_at')}
        recent = sorted(value['tasks'].values(),
                        key=lambda task: (aware_time(task['recorded_at']), task['key']), reverse=True)[:50]
        return {'schema_version': value['schema_version'], 'state': value['state'],
            'updated_at': value.get('updated_at'), 'current': value['current'],
            'run_count': value['run_count'], 'task_count': value['task_count'],
            'current_run': current,
            'recent_tasks': [{key: task.get(key) for key in (
                'key', 'state', 'recorded_at', 'next_retry_at')} for task in recent],
            'recent_tasks_truncated': len(value['tasks']) > 50,
            'task_scope': 'recent_runtime_records_not_authoritative_pending_work'}

    def _wire_rows(self, value):
        # Compare typed bytes only against rows this writer validated itself.
        # JSON alone conflates e.g. the invalid integer key 1 with the string "1".
        encoded = {}
        next_cache = {}
        available = 8 * 1024 * 1024
        for name, section in value.items():
            if name not in {'runs', 'tasks', 'run_refs', 'evenings'} or not isinstance(section, dict):
                reject_credentials({name: section})
                encoded[name] = to_wire({name: section})[name]
                continue
            rows = {}
            for key, row in section.items():
                try:
                    stamp = marshal.dumps(row, 2)
                except (ValueError, TypeError, OverflowError):
                    stamp = None
                identity = (name, key)
                cached = self._validated_rows.get(identity)
                if stamp is not None and cached is not None and cached[0] == stamp:
                    normalized = cached[1]
                else:
                    # Validate keys as well as values, using the original wire rules.
                    reject_credentials({key: row})
                    normalized = to_wire({key: row})[key]
                if stamp is not None and len(stamp) <= available:
                    next_cache[identity] = (stamp, normalized)
                    available -= len(stamp)
                rows[key] = normalized
            encoded[name] = rows
        self._validated_rows = next_cache
        return encoded

    def _write(self, value):
        value = {**value, 'runs': dict(value['runs']), 'tasks': dict(value['tasks'])}
        if value.get('storage_version') != 2:
            if self.path.is_file():
                value['legacy_original'] = self._put_object(raw=self.path.read_bytes())
            value['storage_version'] = 2
        references = value['run_refs'] = dict(value.get('run_refs', {}))
        # Keep enough recent phases for the operational page; full history remains
        # available through read(), never through ordinary tick/status operations.
        candidates = sorted(value['runs'], key=lambda key: (
            value['runs'][key].get('finished_at') or value['runs'][key].get('started_at') or '', key))
        keep = set(candidates[-50:]) | {value.get('current')}
        for key in candidates:
            if key not in keep:
                references[key] = self._put_object(value['runs'].pop(key))
        for key, task in value['tasks'].items():
            history = task['history']
            if task.get('history_ref') and len(history) == 1:
                continue
            previous = None
            for record in history:
                previous = self._put_object({'kind': 'task_history', 'key': task['key'],
                                             'record': record, 'previous': previous})
            value['tasks'][key] = {**task, 'history_ref': previous,
                                   'history_count': len(history), 'history': history[-1:]}
        body = json.dumps(self._wire_rows(value), ensure_ascii=False, separators=(',', ':'))
        payload = (body + "\n").encode('utf-8')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(prefix=".journal-", dir=self.path.parent)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
            directory = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            self._remember_checked_bytes(payload)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def start(self, run_id, *, now, metadata=None):
        run_id, timestamp = _identity(run_id), _time(now)
        with writer_lock(self.settings, reentrant=True):
            value = self._read_live()
            _not_backwards(value, timestamp)
            # An acquired process lock proves prior RUNNING attempts are no longer active.
            for previous in value["runs"].values():
                if previous["state"] == "RUNNING":
                    previous.update(state="INTERRUPTED", finished_at=timestamp,
                                    result={"reason": "PREVIOUS_PROCESS_INTERRUPTED"})
                    previous["attempts"][-1].update(state="INTERRUPTED", finished_at=timestamp,
                        result={"reason": "PREVIOUS_PROCESS_INTERRUPTED"})
            if run_id not in value['runs'] and run_id in value.get('run_refs', {}):
                value['runs'][run_id] = self._get_object(value['run_refs'][run_id])
            row = value["runs"].setdefault(run_id, {"run_id": run_id, "attempts": []})
            attempt = {"attempt": len(row["attempts"]) + 1, "pid": os.getpid(),
                       "state": "RUNNING", "started_at": timestamp, "finished_at": None,
                       "metadata": to_wire(metadata or {}), "steps": [], "phases": [], "result": None}
            row["attempts"].append(attempt)
            row.update(state="RUNNING", started_at=timestamp, finished_at=None, result=None)
            value.update(current=run_id, state="RUNNING", updated_at=timestamp)
            self._write(value)
            return deepcopy(attempt)

    def _running_row(self, run_id, timestamp):
        value = self._read_live()
        _not_backwards(value, timestamp)
        row = value['runs'].get(run_id)
        if row is None or row['state'] != 'RUNNING':
            raise ValueError('流程尚未开始或已结束')
        return value, row

    def context(self, run_id, *, now, **metadata):
        if set(metadata) - {'business_session', 'target_session', 'process_birth'}:
            raise ValueError('未知流程上下文字段')
        timestamp = _time(now)
        with writer_lock(self.settings, reentrant=True):
            value, row = self._running_row(_identity(run_id), timestamp)
            observed = row['attempts'][-1].setdefault('metadata', {})
            if all(observed.get(k) == v for k, v in metadata.items()):
                return
            observed.update(to_wire(metadata))
            target, day = observed.get('target_session'), observed.get('business_session')
            due = evening_due_at(day, self.settings.raw['schedule']) if target and day else None
            if (due and due <= aware_time(row['started_at'])
                    < aware_time(target + 'T09:00:00+08:00')):
                evenings = value.setdefault('evenings', {})
                evenings.setdefault(target, {'session': day, 'due_at': due.isoformat(), 'started_at': row['started_at']})
                value['evenings'] = dict(sorted(evenings.items())[-62:])
            evening = value.get('evenings', {}).get(target, {})
            if (value.get('current') == run_id and observed.get('scheduled') is True
                    and target and day and evening.get('session') == day
                    and 'target_session' in metadata and 'business_session' in metadata):
                self._register_current_archive_rechecks(value, evening, target, run_id, now)
            value['updated_at'] = timestamp
            self._write(value)

    def expect_evening_capture(self, day, target, backup_id, versions, now):
        """Declare this revision before capture or report pinning can fail."""
        if not target:
            return
        with writer_lock(self.settings, reentrant=True):
            value = self._read_live()
            evening = value.get('evenings', {}).get(target)
            if not evening or evening.get('session') != day:
                return
            expected = evening.setdefault('expected_captures', {})
            prior = expected.get(backup_id)
            if prior is not None:
                if prior['versions'] != versions:
                    raise ValueError('归档义务修订不一致')
                return
            expected[backup_id] = {'versions': versions, 'expected_at': _time(now)}
            self._write(value)

    def evening_delivery(self, day, target, backup_id, now, *, versions=None, sealed=False):
        with writer_lock(self.settings, reentrant=True):
            value = self._read_live()
            evening = value.get('evenings', {}).get(target)
            if not evening or evening['session'] != day:
                return
            deliveries = evening.setdefault('deliveries', {})
            record = deliveries.get(backup_id)
            if versions and record is None:
                deliveries[backup_id] = {'versions': versions, 'captured_at': _time(now)}
            elif sealed and record and not record.get('sealed_at'):
                record['sealed_at'] = _time(now)
            else:
                return
            self._write(value)

    def archive_progress(self, backup_id, now, result):
        with writer_lock(self.settings, reentrant=True):
            value = self._read_live()
            for evening in reversed(value.get('evenings', {}).values()):
                row = evening.get('deliveries', {}).get(backup_id)
                if row is None:
                    continue
                if result.get('state') == 'READY' and row.get('verified_at'):
                    return
                progress = result.get('verification_progress') or {}
                row['units_completed'] = progress.get('units_completed', row.get('units_completed', 0))
                row['active_ms'] = row.get('active_ms', 0) + result.get('active_ms', 0)
                row['last_progress_at'] = _time(now)
                if result.get('state') == 'COMPLETE':
                    row.setdefault('sealed_at', _time(now))
                if result.get('state') == 'READY':
                    row.setdefault('verified_at', _time(now))
                self._write(value)
                return

    def expect_archive_verification(self, backup_id, now):
        """Register before the seal is committed, so a crash cannot drop the follow-up."""
        key = 'backup-verify:' + backup_id
        with writer_lock(self.settings, reentrant=True):
            value = self._read_live()
            if key in value['tasks']:
                return
            self._assign_task(value, key, {'state': 'WAITING', 'recorded_at': _time(now),
                'next_retry_at': None, 'result': {'state': 'WAITING', 'backup_id': backup_id,
                                                   'reason': 'ARCHIVE_VERIFICATION_DUE'}})
            self._write(value)

    def historical_rechecks(self, value, target):
        """Only superseded, already verified captures can defer rule-only refresh."""
        scope = value.get('evenings', {}).get(target, {})
        finals = final_capture_candidates(scope)
        if len(finals) != 1:
            return set()
        final = next(iter(finals))
        rows = scope.get('deliveries', {})
        declared = scope.get('expected_captures', {})
        def sealed(key):
            row = rows.get(key, {})
            return (row.get('versions') and row['versions'] == declared.get(key, {}).get('versions')
                    and (row.get('sealed_at') or row.get('seal_confirmed_at')))
        if not sealed(final):
            return set()
        from china_stock_sim.common.policies import policy_digest
        from china_stock_sim.common.validator_sources import sealed_rules
        rules = policy_digest(sealed_rules())
        skipped = set()
        for key, row in rows.items():
            if key == final or not sealed(key) or not row.get('verified_at'):
                continue
            receipt = row.get('verification_receipt') or {}
            checksum = receipt.get('manifest_sha256')
            if (receipt.get('state') != 'READY' or receipt.get('backup_id') != key
                    or not re.fullmatch('[0-9a-f]{64}', checksum or '')
                    or not re.fullmatch('[0-9a-f]{64}', receipt.get('verification_rules_digest') or '')):
                continue
            task = value.get('tasks', {}).get('backup-verify:' + key, {})
            previous = task.get('result') or {}
            if receipt['verification_rules_digest'] == rules and task.get('state') != 'WAITING':
                continue
            if task.get('state') == 'WAITING':
                if (previous.get('recheck_target') != target
                        or previous.get('recheck_manifest_sha256') != checksum
                        or previous.get('reason') not in {'ARCHIVE_RECHECK_REGISTERED',
                            'BACKUP_VALIDATOR_RELEASE_CHANGED', 'BACKUP_VERIFICATION_BUDGET_EXHAUSTED'}):
                    continue
            elif task and task.get('state') != 'COMPLETE' and not (
                    task.get('state') == 'SKIPPED' and previous.get('reason') == 'SUPERSEDED_RULE_RECHECK'):
                continue
            if self._intact_capture_header(key, checksum):
                skipped.add(key)
        return skipped

    def _intact_capture_header(self, key, checksum):
        # Scheduling filter only. Restoration always verifies the entire archive.
        from china_stock_sim.ledger.backup_links import owned_regular
        from china_stock_sim.ledger.document_objects import file_identity
        if not re.fullmatch('daily-workflow-[a-f0-9]{64}', key):
            return False
        try:
            folder = owned_regular(self.settings.root, 'data/backups/ledger/' + key)
            if any(os.path.lexists(folder / name) for name in
                   ('failure.json', 'ledger.sqlite3-wal', 'ledger.sqlite3-shm', 'ledger.sqlite3-journal')):
                return False
            file_identity(owned_regular(folder, 'ledger.sqlite3'))
            path = owned_regular(folder, 'manifest.json')
            stamp = file_identity(path)
            identity, digest = _seal_digest(path, tuple(stamp), checksum)
            return (identity == key and digest == checksum
                    and file_identity(owned_regular(folder, 'manifest.json')) == stamp)
        except (ValueError, OSError, RecursionError):
            return False

    def _register_current_archive_rechecks(self, value, evening, target, run_id, now):
        """Hand off the current batch in the same journal commit as accepting the scheduled target."""
        from china_stock_sim.common.policies import policy_digest
        from china_stock_sim.common.validator_sources import sealed_rules

        rules, timestamp = policy_digest(sealed_rules()), _time(now)
        historical = self.historical_rechecks(value, target)
        # Previously dispatched rule-only work can span a target rollover.
        owners = {(task.get('result') or {}).get('recheck_target')
                  for key, task in value['tasks'].items()
                  if key.startswith('backup-verify:') and task.get('state') == 'WAITING'}
        for owner in owners - {None}:
            deferred = historical if owner == target else self.historical_rechecks(value, owner)
            for identity in sorted(deferred):
                key = 'backup-verify:' + identity
                task = value['tasks'].get(key, {})
                if task.get('state') == 'WAITING' and task['result'].get('recheck_target') == owner:
                    self._assign_task(value, key, {'state': 'SKIPPED', 'recorded_at': timestamp,
                        'next_retry_at': None, 'result': {**task['result'], 'state': 'SKIPPED',
                            'reason': 'SUPERSEDED_RULE_RECHECK'}})
        for identity, row in evening.get('deliveries', {}).items():
            if identity in historical:
                continue
            prior = row.get('verification_receipt') or {}
            declared = evening.get('expected_captures', {}).get(identity)
            complete = row.get('sealed_at') or row.get('seal_confirmed_at') or _confirmed_finish(
                value['tasks'], identity, row, now)
            if (not complete or not row.get('verified_at') or prior.get('state') != 'READY'
                    or prior.get('backup_id') != identity or not re.fullmatch('[0-9a-f]{64}', prior.get('manifest_sha256') or '')
                    or prior.get('verification_rules_digest') == rules
                    or not (prior.get('verification_rules_digest') or declared)
                    or declared and declared.get('versions') != row.get('versions')):
                continue
            key = 'backup-verify:' + identity
            task = value['tasks'].get(key, {})
            waiting = task.get('state') in {'WAITING', 'FAILED'}
            previous = task.get('result') or {}
            if waiting and previous.get('recheck_target'):
                continue
            receipt = dict(previous) if waiting else {
                'state': 'WAITING', 'reason': 'ARCHIVE_RECHECK_REGISTERED', 'backup_id': identity}
            receipt.update(recheck_target=target, recheck_manifest_sha256=prior['manifest_sha256'],
                           registered_rules_digest=rules, registered_by_run=run_id)
            self._assign_task(value, key, {'state': task['state'] if waiting else 'WAITING',
                'recorded_at': timestamp, 'next_retry_at': task.get('next_retry_at') if waiting else None,
                'result': receipt})

    def pending_archive_verifications(self, target, now):
        """Include older evening deliveries that predate durable verification tasks."""
        value = self._read_live()
        tasks = value['tasks']
        scopes = {}
        stale = set()
        from china_stock_sim.common.policies import policy_digest
        from china_stock_sim.common.validator_sources import sealed_rules
        rules = policy_digest(sealed_rules())
        current = value.get('evenings', {}).get(target, {})
        final_ids = final_capture_candidates(current)
        final_ready = any(proof.get('state') == 'READY' and proof.get('backup_id') == key
                          and proof.get('verification_rules_digest') == rules for key in final_ids
                          for proof in [current.get('deliveries', {}).get(key, {}).get('verification_receipt') or {}])
        required = set() if final_ready else final_ids
        historical = self.historical_rechecks(value, target)
        for day, evening in value.get('evenings', {}).items():
            for identity, row in evening.get('deliveries', {}).items():
                old = row.get('verification_receipt') or {}
                if (day == target and identity not in historical and old.get('state') == 'READY' and old.get('verification_rules_digest') != rules
                        and (old.get('verification_rules_digest') or identity in evening.get('expected_captures', {}))):
                    stale.add(identity)
                sealed = row.get('sealed_at') or row.get('seal_confirmed_at') or _confirmed_finish(tasks, identity, row, now)
                if (not row.get('verified_at') or identity in stale) and sealed and (identity not in scopes or day == target):
                    scopes[identity] = (day, row.get('captured_at') or '')
        for key, task in tasks.items():
            if key.startswith('backup-verify:') and task['state'] != 'COMPLETE':
                if (task.get('result') or {}).get('reason') == 'SUPERSEDED_RULE_RECHECK' and task['state'] == 'SKIPPED':
                    continue
                if key.removeprefix('backup-verify:') in historical:
                    continue
                # An already dispatched recheck stays a durable background obligation
                # across target rollover; its prior evening's receipt stays immutable.
                scopes.setdefault(key.removeprefix('backup-verify:'), ('', task['recorded_at']))
        candidates = []
        for identity, (day, captured) in scopes.items():
            task = tasks.get('backup-verify:' + identity, {})
            retry = task.get('next_retry_at')
            if task.get('state') == 'COMPLETE' and identity not in stale:
                continue
            if retry and aware_time(retry) > aware_time(now):
                if (task.get('result') or {}).get('reason') != 'BACKUP_VALIDATOR_RELEASE_CHANGED':
                    continue
                from china_stock_sim.common.validator_sources import release_current
                if not release_current():
                    continue
            # Give another archive a turn before retrying an already attempted one.
            attempted = (task.get('result') or {}).get('checked_at', '')
            candidates.append((identity not in required, attempted, day != target, captured, identity))
        return [identity for *_, identity in sorted(candidates)]

    def record_archive_verification(self, backup_id, now, result, run_id, *, next_retry_at=None):
        """Atomically record this verifier's observation and discharge its own obligation."""
        timestamp = _time(now)
        key = 'backup-verify:' + backup_id
        state = result['state']
        if state == 'READY' and (result.get('backup_id') != backup_id
                or not re.fullmatch('[0-9a-f]{64}', result.get('manifest_sha256') or '')):
            raise ValueError('复验结果与备份清单不匹配')
        with writer_lock(self.settings, reentrant=True):
            value = self._read_live()
            entries = [(target, evening, evening['deliveries'][backup_id])
                       for target, evening in value.get('evenings', {}).items()
                       if backup_id in evening.get('deliveries', {})]
            previous = value['tasks'].get(key, {})
            attempts = (value.get('runs', {}).get(run_id) or {}).get('attempts', [])
            run_target = (attempts[-1].get('metadata') or {}).get('target_session') if attempts else None
            if entries:
                versions = entries[0][2].get('versions')
                if any(row.get('versions') != versions or
                       evening.get('expected_captures', {}).get(backup_id, row).get('versions') != versions
                       for _, evening, row in entries):
                    raise ValueError('同一恢复点在不同交接中的修订不一致')
            selected = []
            rechecking = False
            for target, evening, row in entries:
                prior = row.get('verification_receipt') or {}
                if row.get('verified_at'):
                    if target != run_target:
                        continue
                    from china_stock_sim.common.policies import policy_digest
                    from china_stock_sim.common.validator_sources import sealed_rules
                    rules = policy_digest(sealed_rules())
                    if state == 'READY':
                        if (result.get('verification_rules_digest') != rules or
                                (prior.get('verification_rules_digest') == rules and
                                 prior.get('manifest_sha256') == result.get('manifest_sha256'))):
                            continue
                    elif prior.get('state') != 'READY' or prior.get('verification_rules_digest') == rules:
                        continue
                    rechecking = True
                    owner = evening.get('last_necessary_run') or {}
                    if (state == 'READY' and not owner.get('delivery_generation') and owner.get('finished_at')
                            and prior.get('checked_at') and aware_time(prior['checked_at']) <= aware_time(owner['finished_at'])):
                        row['legacy_close_receipt'] = prior
                selected.append(row)
            recheck_target = (previous.get('result') or {}).get('recheck_target')
            if not selected and (entries or previous.get('state') == 'COMPLETE'):
                # Resume only a previously started, named recheck. An ordinary
                # historical COMPLETE must never reopen merely because rules changed.
                historical = next((row for target, _, row in entries if target == recheck_target), {})
                old = historical.get('verification_receipt') or {}
                if (previous.get('state') not in {'WAITING', 'FAILED'} or not run_target or not recheck_target
                        or run_target <= recheck_target or not historical.get('verified_at')
                        or old.get('state') != 'READY' or old.get('backup_id') != backup_id):
                    return
                if state == 'READY':
                    from china_stock_sim.common.policies import policy_digest
                    from china_stock_sim.common.validator_sources import sealed_rules
                    if result.get('verification_rules_digest') != policy_digest(sealed_rules()):
                        return
                # No historical evening row is updated. Its new observation is
                # recorded only in this backup's own append-only task history.
            receipt = {k: result[k] for k in ('state', 'reason', 'manifest_sha256', 'verification_phase', 'verification_rules_digest')
                       if result.get(k) is not None}
            receipt.update(backup_id=backup_id, run_id=run_id, checked_at=timestamp)
            prior_task = previous.get('result') or {}
            if recheck_target and previous.get('state') in {'WAITING', 'FAILED'}:
                expected_manifest = prior_task.get('recheck_manifest_sha256')
                if state == 'READY' and expected_manifest and result['manifest_sha256'] != expected_manifest:
                    raise ValueError('复验清单与已登记恢复点不符')
                receipt.update({k: prior_task[k] for k in ('recheck_manifest_sha256', 'registered_rules_digest',
                                                          'registered_by_run') if k in prior_task})
            if state != 'READY' and (rechecking or recheck_target):
                receipt['recheck_target'] = recheck_target or run_target
            retry = _time(next_retry_at) if next_retry_at is not None else None
            if retry:
                receipt['next_retry_at'] = retry
            for row in selected:
                # A bounded new-rules recheck advances the durable task. Keep the
                # earlier positive original visible until a new READY replaces it.
                if not row.get('verified_at') or state == 'READY':
                    row['verification_receipt'] = receipt
                row['last_progress_at'] = timestamp
                if state == 'READY':
                    row.setdefault('verified_at', timestamp)
                    if not row.get('sealed_at') and not row.get('seal_confirmed_at'):
                        finish_at = _confirmed_finish(value['tasks'], backup_id, row, now)
                        row['seal_confirmed_at'] = finish_at or timestamp
                        row['seal_confirmation_source'] = 'FINISH_TASK' if finish_at else 'VERIFICATION_READY'
            task_state = ('COMPLETE' if state == 'READY' else 'WAITING' if state == 'WAITING' else 'FAILED')
            self._assign_task(value, key, {'state': task_state, 'recorded_at': timestamp,
                                           'next_retry_at': retry, 'result': receipt})
            self._write(value)

    def phase(self, run_id, phase, *, now, state, session=None, target_session=None,
              account_id=None, result=None):
        if phase not in PHASES or state not in STEP_STATES:
            raise ValueError('流程阶段或状态无效')
        timestamp = _time(now)
        record = {'phase': phase, 'session': session, 'target_session': target_session,
                  'account_id': account_id, 'state': state, 'recorded_at': timestamp,
                  'result': _backup_result_wire(result) if phase == 'backup' else to_wire(result or {})}
        if len(json.dumps(record, ensure_ascii=False)) > 20000:
            raise ValueError('流程阶段摘要过大')
        with writer_lock(self.settings, reentrant=True):
            value, row = self._running_row(_identity(run_id), timestamp)
            row['attempts'][-1].setdefault('phases', []).append(record)
            evening = value.get('evenings', {}).get(target_session)
            if (evening and evening['session'] == session and phase == 'plan' and account_id
                    and state == 'COMPLETE' and record['result'].get('state') == 'FROZEN'
                    and record['result'].get('reason') not in {'FROZEN_PLAN_EXISTS', 'ALREADY_FROZEN'}):
                timing = evening.setdefault('frozen_plan_stages', {})
                if account_id not in timing:
                    started = next((p['recorded_at'] for p in reversed(row['attempts'][-1]['phases'][:-1])
                                    if p['phase'] == phase and p['account_id'] == account_id
                                    and p['session'] == session and p['target_session'] == target_session
                                    and p['state'] == 'RUNNING'), None)
                    if started:
                        timing[account_id] = {'started_at': started, 'finished_at': timestamp,
                                              'elapsed_ms': record['result'].get('elapsed_ms')}
            if evening and evening['session'] == session and phase == 'strategy_four' and state != 'RUNNING':
                data = record['result']
                reason = data.get('collection_reason') or data.get('reason') or data.get('state')
                mark = [reason, data.get('directories_complete'), data.get('directories_required')]
                history = evening.setdefault('s4_history', [])
                if history and history[-1]['mark'] == mark:
                    history[-1].update(last_at=timestamp, rounds=history[-1]['rounds'] + 1)
                else:
                    history.append({'mark': mark, 'first_at': timestamp, 'last_at': timestamp, 'rounds': 1})
                evening['s4_history'] = history[-64:]
            value['updated_at'] = timestamp
            self._write(value)
        return deepcopy(record)

    def step(self, run_id, step_id, *, now, state, result=None):
        if state not in STEP_STATES:
            raise ValueError("流程步骤状态无效")
        run_id, step_id, timestamp = _identity(run_id), _identity(step_id), _time(now)
        with writer_lock(self.settings, reentrant=True):
            value, row = self._running_row(run_id, timestamp)
            record = {"step_id": step_id, "state": state, "recorded_at": timestamp,
                      "result": (_backup_result_wire(result) if step_id.startswith(('backup:', 'backup-finish:', 'backup-verify:'))
                                 else to_wire(result or {}))}
            row["attempts"][-1]["steps"].append(record)
            value["updated_at"] = timestamp
            self._write(value)
            return deepcopy(record)

    def finish(self, run_id, *, now, state, result=None):
        if state not in FINAL_STATES:
            raise ValueError("流程结束状态无效")
        run_id, timestamp = _identity(run_id), _time(now)
        with writer_lock(self.settings, reentrant=True):
            value, row = self._running_row(run_id, timestamp)
            outcome = to_wire(result or {})
            row.update(state=state, finished_at=timestamp, result=outcome)
            row["attempts"][-1].update(state=state, finished_at=timestamp, result=outcome)
            value.update(state=state, updated_at=timestamp)
            outcome=(result or {}).get('run_outcome')
            for target,scope in value.get('evenings',{}).items():
                current = target==(result or {}).get('target_session') and scope.get('session')==(result or {}).get('session')
                deliveries=scope.get('deliveries',{})
                serviced=sorted(k for k,r in deliveries.items()
                                if (r.get('verification_receipt') or {}).get('run_id')==run_id)
                if not outcome or not current:
                    continue
                old=scope.get('last_necessary_run',{})
                witness = (result or {}).get('target_close_witness') or {}
                final_id = witness.get('verified_capture_id')
                generation = capture_generation(scope, final_id)
                close_required = current and outcome == 'COMPLETE' and (result or {}).get('target_close_required') is True
                if close_required and scope.get('expected_captures'):
                    if (not final_id or witness.get('session') != scope.get('session') or
                            witness.get('target_session') != target or not witness.get('delivery_generation') or
                            witness.get('capture_generation') != generation or
                            final_id not in scope['expected_captures']):
                        result = {**(result or {}), 'state':'PARTIAL', 'run_outcome':'WAITING',
                                  'reason':'TARGET_CLOSE_EVIDENCE_CHANGED', 'target_close_required':False}
                        row.update(state='PARTIAL',result=result)
                        row['attempts'][-1].update(state='PARTIAL',result=result)
                        value['state']='PARTIAL'
                        continue
                elif old.get('run_outcome') == 'COMPLETE' and not close_required:
                    continue
                changed=old.get('capture_generation')!=generation
                if changed or close_required or (old.get('run_outcome')!='COMPLETE' and outcome=='COMPLETE'):
                    attempt=row['attempts'][-1]
                    scope['last_necessary_run']={'session':scope['session'],'target_session':target,
                        'run_id':run_id,'invocation':attempt.get('metadata',{}).get('invocation'),
                        'finished_at':timestamp,'run_outcome':outcome,'capture_generation':generation,
                        'serviced_backups':serviced, **(witness if close_required else {})}
            self._write(value)
            return deepcopy(row)

    def get_task(self, key):
        return deepcopy(self._read_live()["tasks"].get(_identity(key)))

    def _assign_task(self, value, key, record):
        previous = value["tasks"].get(key, {})
        if previous.get('history_ref'):
            reference = self._put_object({'kind': 'task_history', 'key': key,
                'record': record, 'previous': previous['history_ref']})
            task = {'key': key, **record, 'history': [record], 'history_ref': reference,
                    'history_count': previous['history_count'] + 1}
        else:
            task = {"key": key, **record, "history": [*previous.get("history", []), record]}
        value["tasks"][key] = task
        return task

    def save_task(self, key, *, now, state, result, next_retry_at=None, run_id=None):
        if state not in STEP_STATES | {"PARTIAL"}:
            raise ValueError("流程任务状态无效")
        key, timestamp = _identity(key), _time(now)
        retry = _time(next_retry_at) if next_retry_at is not None else None
        if retry is not None and aware_time(retry) < aware_time(timestamp):
            raise ValueError("重试时间不能早于任务记录时点")
        with writer_lock(self.settings, reentrant=True):
            if run_id is None:
                value = self._read_live()
                _not_backwards(value, timestamp)
            else:
                if state not in STEP_STATES - {"RUNNING"}:
                    raise ValueError("流程步骤完成状态无效")
                value, run = self._running_row(_identity(run_id), timestamp)
            record = {"state": state, "recorded_at": timestamp,
                      "next_retry_at": retry, "result": (_backup_result_wire(result)
                          if key.startswith(('backup:', 'backup-finish:', 'backup-verify:')) else to_wire(result))}
            task = self._assign_task(value, key, record)
            if run_id is not None:
                run["attempts"][-1]["steps"].append({"step_id": key, "state": state,
                    "recorded_at": timestamp, "result": record["result"]})
            value["updated_at"] = timestamp
            self._write(value)
            return deepcopy(task)
