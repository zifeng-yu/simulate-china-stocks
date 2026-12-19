"""Fail-open, bounded operational events around the three existing task invocations."""

import contextvars
import hashlib
import json
import math
import os
import platform
import re
import shutil
import sys
import threading
import time
import unicodedata
import uuid
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from china_stock_sim.scheduler.process import probe_process

try:
    import resource
except ImportError:  # Resource observations are optional, never an execution prerequisite.
    resource = None

SHANGHAI = ZoneInfo('Asia/Shanghai')
TASKS = frozenset({'workflow', 'homepage', 'upload'})
MAX_EVENT_BYTES = 16_384
MAX_FREEZE_EVENTS = 96
_CURRENT = contextvars.ContextVar('runtime_recorder', default=None)
_STAGE = contextvars.ContextVar('observed_stage', default=None)
_DEFERRED = contextvars.ContextVar('deferred_diagnostics', default=None)
_IDENTIFIER = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}\Z')
_CODE = re.compile(r'[A-Z][A-Z0-9_]{0,79}\Z')
_SENSITIVE = re.compile(r'password|secret|token|api.?key|authorization|credential|bearer', re.I)
_IDS = frozenset({'run_id', 'account_id', 'decision_id', 'publication_id', 'request_id',
                  'plan_id', 'backup_id', 'target_id', 'release_id', 'attempt_id', 'operation_id',
                  'commit_id', 'validation_error_hash', 'job_id', 'progress_key', 'manifest_sha256',
                  'source_identity', 'security_code', 'previous_evidence_sha256', 'current_evidence_sha256', 'step_id', 'pool_observation_id', 'input_hash', 'error_document_sha256'})
_TIMES = frozenset({'next_retry_at', 'server_retry_at', 'started_at', 'finished_at',
                    'observed_at', 'last_success_at', 'source_sampled_at', 'next_due_at',
                    'first_failure_at', 'published_at', 'last_success_slot', 'scheduled_slot', 'confirmed_at', 'last_progress_at',
                    'previous_attempt_finished_at', 'dispatched_at', 'received_at'})
_NUMBERS = frozenset({'attempts', 'retry_failures', 'reviewed_dates', 'full_snapshots', 'full_audits', 'cache_hits',
                      'evidence_bytes', 'snapshot_bytes', 'audit_bytes', 'active_ms', 'sleep_ms', 'overrun_ms', 'checkpoint_bytes',
                      'elapsed_ms', 'tool_exit_code', 'tool_signal', 'timeout_seconds', 'attempt_number', 'statement_revision', 'pending_count', 'windows_omitted', 'batch_number', 'grant_ms',
                      'remaining_ms', 'source_ms', 'extractor_version', 'event_version', 'rejected_count',
                      'directories_complete', 'directories_required', 'remaining_directory_requests', 'remaining_seconds',
                      'remaining_pdf_requests', 'remaining_pdf_bytes', 'remaining_market_requests',
                      'pool_member_count', 'rankable_count', 'candidate_count', 'rule_excluded_count', 'unavailable_count',
                      'requested_bytes', 'reserved_bytes', 'limit_bytes', 'requests_this_run',
                      'report_proofs_recovered', 'inventory_projections_recovered', 'proof_rehash_bytes'})
_DATES = frozenset({'session', 'target_session', 'scheduled_for'})
_CODES = frozenset({'state', 'status', 'error_code', 'last_error', 'reason', 'tool', 'operation', 'remote_check', 'last_confirmed_step', 'receipt_state', 'pause_reason', 'dispatch_state', 'run_outcome', 'handoff_reason', 'disclosure_reason'})
_LABELS = frozenset({'source', 'category'})
_FLAGS = frozenset({'changed', 'recovered', 'republished', 'budget_exhausted', 'advanced', 'dispatched'})
# Required scalar observations for versioned supplementary events. Old records
# remain queryable as their original version, with no fields filled from today.
EVENT_INPUTS = {
    "disclosure.transport_failure": ("source", "category", "operation", "reason"),
    "strategy.input_coverage": ("account_id", "target_session", "state"),
    "strategy.pool_wait": ("account_id", "target_session", "state", "reason"),
    "strategy.model_dispatch": ("account_id", "target_session", "decision_id", "attempt_id", "dispatched"),
    "ledger.prepare_commit": ("account_id", "target_session", "operation_id", "state", "reason",
                              "attempt_number", "elapsed_ms"),
    "strategy.model_validation": ("account_id", "target_session", "decision_id", "attempt_id", "state", "reason"),
    "strategy.input_profile": ("account_id", "stage_id", "samples", "interval_ms"),
    "execution.freeze_profile": ("account_id", "stage_id", "samples", "interval_ms"),
    "backup.delivery_progress": ("run_id", "backup_id", "verification_progress"),
    "backup.checkpoint_links": ("backup_id", "cache_hits"),
    "data_request": ("request_id", "source", "category", "status"),
    "market.event_conflict": ("job_id", "operation_id", "session", "source_identity", "input_hash", "observed_at", "reason"),
    "market.month_end_prewarm": ("target_session", "state"),
    "workflow.proposal_review": ("account_id", "session", "security_code", "statement_revision", "reason",
                                 "observed_at", "previous_evidence_sha256", "current_evidence_sha256"),
    "workflow.statement_review": ("account_id", "session", "reason", "reviewed_dates", "changed", "active_ms"),
    "workflow.due_proof": ("account_id", "session", "target_session", "reason", "reviewed_dates", "active_ms"),
    "workflow.cutoff_wait": ("target_session", "started_at", "next_retry_at"),
    "workflow.cutoff_wake": ("target_session", "started_at", "next_retry_at", "elapsed_ms"),
    "archive": ("status",), "maintenance": ("status",),
    "upload_state": ("target_id", "state"), "upload_release": ("target_id", "release_id", "published_at"),
    "upload.failure": ("target_id", "error_code", "scheduled_slot", "started_at", "finished_at", "next_retry_at", "receipt_state"),
    **{f"upload.{step}": ("tool", "operation", "last_confirmed_step", "timeout_seconds", "error_code")
       for step in ("inspect", "verify_current", "staging", "transfer", "switch", "verify_staged", "activate", "remote")},
    "exception": ("exception",),
    "market.pool_publication": ("session", "target_session", "pool_observation_id", "input_hash",
                                "pool_member_count", "published_at", "confirmed_at"),
    "market.dividend_probe": ("request_id", "run_id", "reason"),
    "market.dividend_rejection": ("request_id", "run_id", "source_identity", "observed_at", "rejected_count"),
    "disclosure.batch": ("batch_number", "status", "grant_ms", "observed_at"),
    "disclosure.document": ("request_id", "source_identity", "reason", "operation_id", "extractor_version"),
    "disclosure.grant": ("progress_key", "reason", "remaining_seconds", "remaining_directory_requests"),
    "disclosure.collection": ("target_session", "operation_id", "state", "directories_required"),
}


# These stages expose financial and publication evidence through their ordinary
# STAGE envelopes. Identities are checked on start, result and error alike.
STAGE_INPUTS = {
    'execution.freeze_commit': ('account_id', 'target_session'),
    'execution.freeze_result': ('account_id', 'target_session'),
    'strategy.provider_call': ('account_id', 'target_session', 'decision_id', 'attempt_id'),
    **{f'report.{name}': ('account_id',) for name in (
        'account_result', 'account_snapshot', 'audit', 'audit_exports', 'market_display')},
    **{f'report.{name}': ('run_id',) for name in ('snapshot', 'verify_release', 'render')},
    'report.confirm': ('run_id', 'account_id'),
    'backup.snapshot': ('run_id', 'session', 'account_id'),
    **{f'backup.{name}': ('run_id', 'session', 'backup_id') for name in (
        'capture', 'verify', 'verify_delivery')},
    'backup.write': ('run_id', 'session'),
}


_EXCEPTION_SUMMARIES = {
    'OverflowError': 'NUMERIC_OR_RECORD_SIZE_LIMIT', 'MemoryError': 'MEMORY_LIMIT',
    'TimeoutError': 'OPERATION_TIMEOUT', 'PermissionError': 'PERMISSION_DENIED',
    'FileNotFoundError': 'FILE_NOT_FOUND', 'KeyboardInterrupt': 'USER_INTERRUPTED',
    'SystemExit': 'PROCESS_EXIT', 'ValueError': 'INVALID_VALUE',
    'OSError': 'OPERATING_SYSTEM_ERROR', 'RuntimeError': 'RUNTIME_ERROR',
}


def safe_exception(value):
    """Validate a bounded diagnostic; never accept arbitrary messages or frame locals."""
    if not isinstance(value, dict) or not isinstance(value.get('chain'), list):
        return None
    chain, remaining = [], 24
    for item in value['chain'][:6]:
        if not isinstance(item, dict):
            continue
        name = item.get('type')
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,79}', name):
            name = 'Exception'
        if _SENSITIVE.search(name):
            name = 'Exception'
        frames = []
        supplied = item.get('frames', [])
        for frame in supplied[:24] if isinstance(supplied, list) else []:
            if not isinstance(frame, dict) or remaining <= 0:
                break
            file, function, line = (frame.get(k) for k in ('file', 'function', 'line'))
            if (not isinstance(file, str) or len(file) > 160
                    or not re.fullmatch(r'[A-Za-z0-9_./-]+\.py', file)
                    or Path(file).is_absolute() or '..' in Path(file).parts
                    or _SENSITIVE.search(file)
                    or not isinstance(function, str) or _SENSITIVE.search(function)
                    or not re.fullmatch(r'(?:[A-Za-z_][A-Za-z0-9_]{0,79}|<module>|<lambda>)', function)
                    or type(line) is not int or not 0 < line < 10_000_000):
                continue
            frames.append({'file': file, 'function': function, 'line': line})
            remaining -= 1
        chain.append({'type': name, 'summary': _EXCEPTION_SUMMARIES.get(name, 'EXCEPTION_RAISED'),
                      'relation': item.get('relation') if item.get('relation') in {
                          'raised', 'cause', 'context'} else 'raised', 'frames': frames})
    body = {'chain': chain, 'truncated': value.get('truncated') is True,
            'message_policy': 'TYPE_SUMMARY_ONLY_NO_ARGS_LOCALS_OR_SOURCE'}
    body['fingerprint'] = hashlib.sha256(json.dumps(body, sort_keys=True,
        separators=(',', ':')).encode()).hexdigest()
    return body


def _exception_details(exc, root):
    chain, seen, remaining = [], set(), 24
    relation, truncated = 'raised', False
    while isinstance(exc, BaseException) and id(exc) not in seen and len(chain) < 6:
        seen.add(id(exc))
        frames, trace = [], exc.__traceback__
        while trace is not None:
            if remaining <= 0:
                truncated = True
                break
            try:
                file = Path(trace.tb_frame.f_code.co_filename).resolve().relative_to(root).as_posix()
                frames.append({'file': file, 'function': trace.tb_frame.f_code.co_name,
                               'line': trace.tb_lineno})
                remaining -= 1
            except (OSError, ValueError):
                pass
            trace = trace.tb_next
        chain.append({'type': type(exc).__name__, 'relation': relation, 'frames': frames})
        if exc.__cause__ is not None:
            exc, relation = exc.__cause__, 'cause'
        elif not exc.__suppress_context__:
            exc, relation = exc.__context__, 'context'
        else:
            exc = None
    return safe_exception({'chain': chain, 'truncated': truncated or exc is not None})


def _exception(exc, root):
    try:
        return _exception_details(exc, root)
    except Exception:
        return safe_exception({'chain': [{'type': 'Exception', 'frames': []}], 'truncated': True})


def _now():
    return datetime.now(SHANGHAI).isoformat()


def _number(value):
    try:
        return (not isinstance(value, bool) and isinstance(value, (int, float))
                and math.isfinite(value) and value >= 0)
    except (OverflowError, ValueError):
        return False


def _identifier(value):
    return (isinstance(value, str) and _IDENTIFIER.fullmatch(value)
            and not _SENSITIVE.search(value))


def _account_identifier(value):
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= 256
            and not _SENSITIVE.search(value)
            and all(unicodedata.category(char)[0] in {'L', 'N', 'M'}
                    or char in ' _.-:' for char in value))


def _field_identity(key, value):
    if key in {'target_id', 'release_id'}:
        return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value)
    return _account_identifier(value) if key == 'account_id' else _identifier(value)


def _code(value):
    return isinstance(value, str) and _CODE.fullmatch(value) and not _SENSITIVE.search(value)


def _instant(value):
    if not isinstance(value, str) or len(value) > 40:
        return False
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.tzinfo is not None and parsed.utcoffset() is not None
    except (ValueError, TypeError, OverflowError):
        return False


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def retention_change_fields(fields):
    """Expose the changed retention object without recording arbitrary filesystem names."""
    if fields.get('reason') not in ('RETENTION_EVIDENCE_CHANGED', 'RETENTION_FILE_CHANGED'):
        return {}
    result = {}
    path = fields.get('evidence_path')
    if isinstance(path, str) and re.fullmatch(
            r'logs/runtime/\d{4}-\d{2}-\d{2}/[0-9a-f]{32}\.jsonl|'
            r'data/backups/runtime/\d{4}-\d{2}-\d{2}/[0-9a-f]{64}(?:\.tar\.gz|\.manifest\.json)|'
            r'logs/runtime-rotated/(?:scheduler-launchd|dashboard-refresh|publishing-launchd)'
            r'\.(?:stdout|stderr)\.log/[0-9a-f]{64}\.log(?:\.gz(?:\.json)?)?', path):
        result['evidence_path'] = path
    for key in ('expected_size', 'observed_size', 'deleted_count'):
        value = fields.get(key)
        if key in fields and (value is None or type(value) is int and 0 <= value < 2 ** 53):
            result[key] = value
    if fields.get('evidence_change') in ('MISSING', 'CHANGED_WHILE_READING', 'IDENTITY_CHANGED'):
        result['evidence_change'] = fields['evidence_change']
    return result


def safe_fields(fields, root=None):
    """Only public scalar identities/codes; never arbitrary result bodies or exception text."""
    result = retention_change_fields(fields)
    known = _IDS | _TIMES | _NUMBERS | _DATES | _CODES | _LABELS | _FLAGS
    for key, value in fields.items():
        if key in known and value is None:
            result[key] = None  # Explicit unknown/not-applicable is not missing evidence.
        elif key in _IDS | _LABELS and _field_identity(key, value):
            result[key] = value
        elif key == "missing_windows" and isinstance(value, (tuple, list)):
            windows = [dict(market=v["market"], date=v["date"]) for v in value[:64]
                       if isinstance(v, dict) and v.get("market") in ("SH", "SZ") and _day(v.get("date"))]
            result[key] = windows
            if len(windows) < len(value):
                result["windows_omitted"] = len(value) - len(windows)
        elif key == 'lock_observation':
            from .ledger_lock_observation import safe_observation
            proof = safe_observation(value)
            if proof:
                result[key] = proof
        elif key == "request_counts" and isinstance(value, dict):
            result[key] = {k: v for k, v in value.items() if k in {
                "dispatched", "succeeded", "failed", "budget_paused"} and type(v) is int and 0 <= v <= 10**9}
        elif key in _TIMES and _instant(value):
            result[key] = value
        elif key == 'scheduled_for' and _instant(value):
            # Current publishing uses a slot instant; historical events used a day.
            result[key] = value
        elif key in _DATES and _day(value):
            result[key] = value
        elif key in _NUMBERS and type(value) is int and 0 <= value <= (
                (1 << 53) - 1 if key in {'evidence_bytes', 'snapshot_bytes', 'audit_bytes', 'proof_rehash_bytes'} else 1_000_000_000):
            result[key] = value
        elif key in _FLAGS and type(value) is bool:
            result[key] = value
        elif key in _CODES and (value is None or _code(value)):
            result[key] = value
        elif key == 'status' and isinstance(value, str) and root is not None:
            # Homepage success links its immutable sample, never an arbitrary local path.
            path = Path(value)
            if path.is_absolute():
                try:
                    path = path.relative_to(root)
                except ValueError:
                    continue
            relative = path.as_posix()
            if re.fullmatch(r'reports/dashboard-snapshots/[0-9a-f]{64}\.json', relative):
                result['status'] = relative
    decision = fields.get('decision')
    if 'decision_id' not in result and isinstance(decision, dict):
        identity = decision.get('decision_id')
        if (identity is None and 'decision_id' in decision) or _identifier(identity):
            result['decision_id'] = identity
    omitted = {key for key in fields if key in known and key not in result}
    if isinstance(decision, dict) and 'decision_id' in decision and 'decision_id' not in result:
        omitted.add('decision_id')
    if isinstance(fields.get('omitted_fields'), list):
        omitted.update(key for key in fields['omitted_fields'] if isinstance(key, str) and key in known)
    if omitted:
        result.update(omitted_fields=sorted(omitted), omitted_field_count=len(omitted))
    return result


def _safe_metrics(value):
    if not isinstance(value, dict):
        return {}
    numeric = {'elapsed_seconds', 'cpu_user_seconds', 'cpu_system_seconds',
               'child_cpu_user_seconds', 'child_cpu_system_seconds', 'cpu_percent_one_core',
               'peak_rss_bytes', 'disk_free_bytes'}
    result = {key: v for key, v in value.items() if key in numeric
              and (v is None or _number(v))}
    result['peak_rss_scope'] = 'PROCESS_LIFETIME_NOT_INTERVAL_DELTA'
    return result


def _root(path):
    """Resolve the explicit project root, but never follow links below that boundary."""
    return Path(path).resolve(strict=True)


def owned(root, relative):
    root = _root(root)
    path = Path(relative)
    if path.is_absolute() or '..' in path.parts:
        raise ValueError('RUNTIME_UNSAFE_PATH')
    current = root
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError('RUNTIME_UNSAFE_PATH')
    return current


def _error():
    try:
        sys.stderr.write('RUNTIME_RECORDING_UNAVAILABLE\n')
        sys.stderr.flush()
    except Exception:
        pass


def _rss_bytes(value, system):
    if not _number(value):
        return None
    if system == 'Darwin':
        return int(value)
    if system == 'Linux':
        return int(value * 1024)
    return None


def measurement():
    """Optional raw resource observation. No system-wide process or environment scan."""
    result = {'monotonic': None, 'cpu_user': None, 'cpu_system': None,
              'child_cpu_user': None, 'child_cpu_system': None,
              'peak_rss_bytes': None, 'disk_free_bytes': None}
    try:
        result['monotonic'] = time.monotonic()
    except Exception:
        pass
    if resource is not None:
        try:
            usage = resource.getrusage(resource.RUSAGE_SELF)
            result.update(cpu_user=usage.ru_utime, cpu_system=usage.ru_stime,
                          peak_rss_bytes=_rss_bytes(usage.ru_maxrss, platform.system()))
        except Exception:
            pass
        try:
            children = resource.getrusage(resource.RUSAGE_CHILDREN)
            result.update(child_cpu_user=children.ru_utime, child_cpu_system=children.ru_stime)
        except Exception:
            pass
    current = _CURRENT.get()
    if current is not None:
        try:
            result['disk_free_bytes'] = shutil.disk_usage(current.root).free
        except Exception:
            pass
    return result


def measure_since(start):
    start = start if isinstance(start, dict) else {}
    end = measurement()

    def delta(key):
        left, right = start.get(key), end.get(key)
        return round(right - left, 6) if _number(left) and _number(right) and right >= left else None

    elapsed, user, system = delta('monotonic'), delta('cpu_user'), delta('cpu_system')
    return _safe_metrics({'elapsed_seconds': elapsed, 'cpu_user_seconds': user,
        'cpu_system_seconds': system, 'child_cpu_user_seconds': delta('child_cpu_user'),
        'child_cpu_system_seconds': delta('child_cpu_system'),
        'cpu_percent_one_core': round(100 * (user + system) / elapsed, 3)
        if elapsed and user is not None and system is not None else None,
        'peak_rss_bytes': end.get('peak_rss_bytes'), 'disk_free_bytes': end.get('disk_free_bytes')})


def _runtime_info():
    result = {}
    for key, getter in [('python', platform.python_version), ('os', platform.system),
                        ('os_release', platform.release), ('architecture', platform.machine)]:
        try:
            value = getter()
            result[key] = value if isinstance(value, str) and re.fullmatch(
                r'[A-Za-z0-9_.+-]{1,80}', value) else None
        except Exception:
            result[key] = None
    try:
        result['cpu_count'] = os.cpu_count()
    except Exception:
        result['cpu_count'] = None
    return result


def _identity(root):
    try:
        from .identity import capture_identity

        value = capture_identity(root)
        identity = value.get('identity_id')
        manifest = value.get('manifest_path')
        if (value.get('state') != 'READY' or not isinstance(identity, str)
                or not re.fullmatch(r'[0-9a-f]{64}', identity)
                or manifest != f'data/normalized/runtime-evidence/identities/{identity}.json'):
            raise ValueError('INVALID_IDENTITY')
        result = {'state': 'READY', 'identity_id': identity, 'manifest_path': manifest}
        for key in ('source_file_count', 'configuration_file_count'):
            if type(value.get(key)) is int and 0 <= value[key] <= 100_000:
                result[key] = value[key]
        return result
    except Exception:
        _error()
        return {'state': 'UNAVAILABLE', 'reason': 'IDENTITY_CAPTURE_FAILED'}


class _Recorder:
    def __init__(self, root, task, scheduled, options):
        self.root, self.task = _root(root), task
        if task not in TASKS:
            raise ValueError('RUNTIME_INVALID_TASK')
        self.invocation_id = uuid.uuid4().hex
        from .net_time import stamp
        self.net_start = stamp() if task == 'workflow' else None
        self.started_at = _now()
        self.relative = f'logs/runtime/{self.started_at[:10]}/{self.invocation_id}.jsonl'
        self.lock = threading.RLock()
        self.fd, self.sequence, self.dropped = None, 0, 0
        self.reported_failure = False
        self.scheduled = bool(scheduled)
        self.options = {k: v for k, v in (options or {}).items()
                        if k in {'download', 'republish'} and type(v) is bool}

        self.detailed_diagnostics = task == 'workflow' and (options or {}).get('detailed_diagnostics') is True
        if self.detailed_diagnostics:
            self.options['detailed_diagnostics'] = True

    def failed(self, count=1):
        self.dropped += count
        deferred = _DEFERRED.get()
        if deferred is not None and deferred[0] is self:
            return
        if not self.reported_failure:
            self.reported_failure = True
            _error()

    def begin(self):
        try:
            path = owned(self.root, self.relative)
            path.parent.mkdir(parents=True, exist_ok=True)
            owned(self.root, self.relative)
            self.fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND
                              | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        except Exception:
            self.failed()
            return
        try:
            birth = probe_process(os.getpid()).get('birth')
        except Exception:
            birth = None
        if not isinstance(birth, str) or not re.fullmatch(r'[A-Za-z0-9 :+\-]{1,80}', birth):
            birth = None
        timing = {'net_clock': self.net_start, 'net_timing_contract': 1} if self.net_start else {}
        self.write('START', pid=os.getpid(), process_birth=birth, **timing,
                   event_contract_version=1, scheduled=self.scheduled, trigger='SCHEDULED' if self.scheduled else 'MANUAL',
                   options=self.options, identity=_identity(self.root), runtime_info=_runtime_info())

    def _row(self, event, fields):
        self.sequence += 1
        row = {'schema_version': 1, 'event': event, 'invocation_id': self.invocation_id,
               'task': self.task, 'recorded_at': fields.get('recorded_at') or (self.started_at if event == 'START' else _now()),
               'sequence': self.sequence, **fields}
        raw = (json.dumps(row, ensure_ascii=False, sort_keys=True,
                          allow_nan=False, separators=(',', ':')) + '\n').encode()
        if len(raw) > MAX_EVENT_BYTES:
            raise ValueError('EVENT_TOO_LARGE')
        return row, raw

    def write(self, event, **fields):
        with self.lock:
            if self.fd is None:
                self.failed()
                return
            try:
                row, raw = self._row(event, fields)
                self._append(raw)
                if event in ('START', 'END'):
                    from .service_receipts import boundary
                    boundary(self.root, row)
            except Exception:
                self.failed()

    def _append(self, data):
        remaining = memoryview(data)
        start = os.lseek(self.fd, 0, os.SEEK_END)
        written = 0
        try:
            while remaining:
                count = os.write(self.fd, remaining)
                if count <= 0:
                    raise OSError('WRITE_FAILED')
                written += count
                remaining = remaining[count:]
            os.fsync(self.fd)
        except OSError:
            if 0 < written < len(data):
                # Keep complete lines and let the next event start on a new boundary.
                end = data.rfind(b'\n', 0, written) + 1
                os.ftruncate(self.fd, start + end)
            raise

    def write_batch(self, events):
        """Flush one bounded group after the financial callback, retaining every event envelope."""
        if not events:
            return
        with self.lock:
            if self.fd is None or len(events) > MAX_FREEZE_EVENTS:
                self.failed(len(events))
                return
            data = bytearray()
            pending = 0
            for event, fields in events:
                try:
                    _, raw = self._row(event, fields)
                    data.extend(raw)
                    pending += 1
                except Exception:
                    self.failed()
            if pending:
                try:
                    self._append(data)
                except Exception:
                    self.failed(pending)
            if self.dropped and not self.reported_failure:
                self.failed(0)

    def close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except Exception:
                self.failed()
            self.fd = None


def _record(recorder, event, **fields):
    try:
        context = _STAGE.get()
        if context and context[0] is recorder:
            for key, value in context[1].items():
                fields.setdefault(key, value)
        deferred = _DEFERRED.get()
        if deferred is not None and deferred[0] is recorder:
            if len(deferred[1]) >= MAX_FREEZE_EVENTS:
                recorder.failed()
                if event not in {'STAGE_END', 'STAGE_ERROR'}:
                    return
                optional = next((i for i, entry in enumerate(deferred[1]) if entry[0] == 'EVENT'), None)
                if optional is None:
                    return
                deferred[1].pop(optional)
            deferred[1].append((event, dict(fields, recorded_at=_now())))
        else:
            recorder.write(event, **fields)
    except Exception:
        recorder.failed()


def _summary(recorder, value):
    try:
        return safe_fields(value, recorder.root) if isinstance(value, dict) else {}
    except Exception:
        recorder.failed()
        return {}


def invocation_location():
    recorder = _CURRENT.get()
    return [recorder.started_at[:10], recorder.invocation_id] if recorder else None


def workflow_end_recordable(root):
    """Can this workflow invocation still produce its own complete END at this root?"""
    recorder = _CURRENT.get()
    return bool(recorder and recorder.task == 'workflow' and recorder.root == root
                and recorder.fd is not None and recorder.sequence > 0 and not recorder.dropped)


def emit_event(kind, **fields):
    """Append a safe scalar event in an invocation, otherwise perform no IO."""
    recorder = _CURRENT.get()
    if recorder is None:
        return
    try:
        if (not isinstance(kind, str) or not re.fullmatch(r'[a-z][a-z0-9_.]{0,63}', kind)
                or _SENSITIVE.search(kind)):
            recorder.failed()
            return
        if kind in EVENT_INPUTS:
            fields.setdefault('event_version', 1)
        _record(recorder, 'EVENT', kind=kind, **safe_fields(fields, recorder.root))
    except Exception:
        recorder.failed()


def record_exception(exc, **identity):
    """Record a caught exception in the active invocation; no context means no IO."""
    recorder = _CURRENT.get()
    if recorder is None:
        return None
    try:
        diagnostic = _exception(exc, recorder.root)
        _record(recorder, 'EVENT', kind='exception', event_version=1, exception=diagnostic,
                **safe_fields(identity, recorder.root))
        return diagnostic['fingerprint']
    except Exception:
        recorder.failed()
        return None


def _measure_stage_costs(callback, recorder, fields, event):
    """Sample only stack locations. Each sample belongs to one cost category."""
    owner = threading.get_ident()
    stopped = threading.Event()
    counts = dict(market=0, ledger=0, evidence=0, calculation=0)

    def sample():
        while not stopped.wait(0.10):
            frame = sys._current_frames().get(owner)
            category = 'calculation'
            while frame is not None:
                module = frame.f_globals.get('__name__', '')
                if module in {'china_stock_sim.common.policies', 'china_stock_sim.common.wire',
                              'china_stock_sim.ledger.decision_evidence', 'china_stock_sim.market.raw_validation',
                              'china_stock_sim.ledger.document_objects'}:
                    category = 'evidence'
                    break
                if category == 'calculation':
                    if module.startswith('china_stock_sim.market.'):
                        category = 'market'
                    elif module.startswith('china_stock_sim.ledger.'):
                        category = 'ledger'
                if frame.f_code is _measure_stage_costs.__code__:
                    break
                frame = frame.f_back
            counts[category] += 1
            del frame

    observer = threading.Thread(target=sample, daemon=True)
    try:
        observer.start()
    except RuntimeError:
        return callback()
    try:
        return callback()
    finally:
        stopped.set()
        observer.join()
        _record(recorder, 'EVENT', kind=event, interval_ms=100,
                samples=counts, **{**fields, 'event_version': 1})


def _backup_delivery_progress(result):
    if not isinstance(result, dict):
        return {}
    progress = result.get('verification_progress')
    if not isinstance(progress, dict):
        return {}
    fields = ('units_completed', 'units_this_call', 'units_reused', 'units_invalidated',
              'original_proof_hits', 'strategy_rows_skipped', 'dependencies_rebound', 'daily_units_reused', 'daily_rows_reused', 'daily_exports_reused',
              'prefix_rows_hashed', 'prefix_rows_reused', 'checkpoint_ms',
              'slice_elapsed_ms', 'slice_overrun_ms', 'changed_dependency_count', 'required_unit_ms')
    summary = {key: progress[key] for key in fields
               if type(progress.get(key)) is int and 0 <= progress[key] <= 1_000_000_000}
    if progress.get('operation') in ('capture_seal', 'independent_verify'):
        summary['operation'] = progress['operation']
    phase = result.get('verification_phase')
    for key in ('prefix_bytes_hashed', 'checkpoint_bytes', 'checkpoint_root_bytes', 'checkpoint_parts', 'checkpoint_written_bytes',
                'checkpoint_written_parts'):
        if type(progress.get(key)) is int and 0 <= progress[key] <= 2**53 - 1:
            summary[key] = progress[key]
    if isinstance(progress.get('checkpoint_digest'), str) and re.fullmatch('[0-9a-f]{64}', progress['checkpoint_digest']):
        summary['checkpoint_digest'] = progress['checkpoint_digest']
    if phase in ('core', 'members', 'strategy', 'original', 'binding', 'export', 'copy', 'closure', 'final', 'cached', 'complete', 'restore'):
        summary['phase'] = phase
    for key in ('resumed', 'proof_reused', 'extended_first_unit'):
        if type(progress.get(key)) is bool:
            summary[key] = progress[key]
    times = progress.get('unit_active_ms')
    if isinstance(times, dict):
        summary['unit_active_ms'] = {
            key: times[key] for key in ('core', 'member', 'format', 'original', 'binding', 'export', 'copy')
            if type(times.get(key)) is int and 0 <= times[key] <= 1_000_000_000
        }
    return summary


def record_backup_delivery_progress(result, *, run_id, backup_id):
    recorder = _CURRENT.get()
    if recorder is None:
        return
    progress = _backup_delivery_progress(result)
    if progress:
        identity = _summary(recorder, {'run_id': run_id, 'backup_id': backup_id})
        _record(recorder, 'EVENT', kind='backup.delivery_progress', event_version=1,
                verification_progress=progress, **identity)


def stage(name, callback, **identity):
    """Measure a stage while preserving the callback value or original exception object."""
    recorder = _CURRENT.get()
    if recorder is None:
        return callback()
    valid = (isinstance(name, str) and re.fullmatch(r'[a-z][a-z0-9_.]{0,63}', name)
             and not _SENSITIVE.search(name))
    if not valid:
        recorder.failed()
        return callback()
    parent = _STAGE.get()
    fields = {k: v for k, v in _summary(recorder, identity).items()
              if k in _IDS | _DATES | _NUMBERS | {'omitted_fields', 'omitted_field_count'}}
    if parent and parent[0] is recorder:
        for key in ('run_id', 'account_id', 'session', 'target_session', 'backup_id', 'attempt_id'):
            if key in parent[1]:
                fields.setdefault(key, parent[1][key])
        fields['parent_stage_id'] = parent[1]['stage_id']
    stage_id = uuid.uuid4().hex
    context = _STAGE.set((recorder, dict(fields, stage_id=stage_id)))
    token = None
    pending = []
    if name in {'strategy.freeze', 'execution.freeze_commit', 'strategy.model'} and _DEFERRED.get() is None:
        token = _DEFERRED.set((recorder, pending))
    try:
        return _run_stage(name, callback, recorder, stage_id, fields)
    finally:
        _STAGE.reset(context)
        if token is not None:
            _DEFERRED.reset(token)
            try:
                recorder.write_batch(pending)
            except Exception:
                recorder.failed(len(pending))


def _run_stage(name, callback, recorder, stage_id, fields):
    start = measurement()
    if name in STAGE_INPUTS:
        fields = {**fields, 'event_version': 1}
    _record(recorder, 'STAGE_START', stage=name, stage_id=stage_id, **fields)
    try:
        if recorder.detailed_diagnostics and name == 'strategy.assemble' and fields.get('account_id') == 'S1-LT':
            result = _measure_stage_costs(callback, recorder, fields, 'strategy.input_profile')
        elif recorder.detailed_diagnostics and name == 'execution.freeze_commit':
            result = _measure_stage_costs(callback, recorder, fields, 'execution.freeze_profile')
        else:
            result = callback()
    except BaseException as exc:
        _record(recorder, 'STAGE_ERROR', stage=name, stage_id=stage_id, **fields,
                error_code='STAGE_CALLBACK_RAISED', metrics=measure_since(start),
                exception=_exception(exc, recorder.root))
        raise
    summary = _summary(recorder, result)
    _record(recorder, 'STAGE_END', stage=name, stage_id=stage_id, **fields,
            result=summary, metrics=measure_since(start))
    return result


def run_observed(root, task, callback, *, scheduled=False, options=None, handled_exceptions=()):
    """Observe one invocation without changing its return, exception, or business locks."""
    try:
        recorder = _Recorder(root, task, scheduled, options)
    except Exception:
        _error()
        if task == 'workflow':
            from .net_time import recording_unavailable
            recording_unavailable(root)
        return callback()
    token = _CURRENT.set(recorder)
    start = measurement()
    handle = None
    timing_end = {}
    try:
        try:
            recorder.begin()
            if recorder.net_start and recorder.fd is not None:
                from .net_time import begin_process
                handle = begin_process(recorder, recorder.net_start)
            elif recorder.net_start:
                from .net_time import recording_unavailable
                recording_unavailable(root)
        except Exception:
            recorder.failed()
            if task == 'workflow':
                from .net_time import recording_unavailable
                recording_unavailable(root)
        try:
            value = callback()
        except BaseException as exc:
            exit_code = None
            if isinstance(exc, SystemExit):
                exit_code = exc.code if type(exc.code) is int else 0 if exc.code is None else 1
            elif isinstance(exc, KeyboardInterrupt):
                exit_code = 130
            else:
                try:
                    if isinstance(exc, handled_exceptions):
                        exit_code = 2  # Only the caller's explicit catch/exit contract proves this.
                except TypeError:
                    recorder.failed()
            from .net_time import ending_fields
            timing_end = ending_fields(handle)
            _record(recorder, 'END', **timing_end, result_state='EXCEPTION', exit_code=exit_code,
                    error_code='CALLBACK_RAISED', metrics=measure_since(start),
                    dropped_events=recorder.dropped, exception=_exception(exc, recorder.root))
            raise
        result, exit_code = value if isinstance(value, tuple) and len(value) == 2 else ({}, None)
        summary = _summary(recorder, result)
        from .net_time import ending_fields
        timing_end = ending_fields(handle)
        _record(recorder, 'END', **timing_end, result_state=summary.get('state') or 'UNKNOWN',
                exit_code=exit_code if type(exit_code) is int else None,
                result=summary, metrics=measure_since(start), dropped_events=recorder.dropped)
        return value
    finally:
        try:
            if handle:
                from .net_time import end_process, stamp
                end_process(handle, timing_end.get("net_clock") or stamp())
        except Exception:
            recorder.failed()
        recorder.close()
        _CURRENT.reset(token)
