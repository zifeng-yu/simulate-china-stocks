"""One recoverable end-of-day cycle, using only public layer interfaces."""

import hashlib
import json
import os
import sqlite3
from contextlib import nullcontext
from dataclasses import asdict
from datetime import datetime, timedelta
from time import monotonic
from uuid import uuid4

from china_stock_sim.application import archive_finance
from china_stock_sim.application.execution import ExecutionApplication
from china_stock_sim.application.strategy import StrategyApplication
from china_stock_sim.application.workflow_calendar import WorkflowCalendar
from china_stock_sim.application.workflow_data import WorkflowData
from china_stock_sim.application.workflow_due import WorkflowDueReuse
from china_stock_sim.application.workflow_ledger import LedgerWorkflow, safe_error
from china_stock_sim.application.workflow_observation import observed, stage_outcome
from china_stock_sim.application.workflow_strategy_four import (
    current_wait,
    cutoff_receipt,
    inspect_optional,
    optional_round,
    planning_status,
    prepare_evening,
    refresh_frozen_receipt,
)
from china_stock_sim.common import validator_sources
from china_stock_sim.common.policies import policy_digest
from china_stock_sim.common.strategy_definitions import get_definition
from china_stock_sim.common.strategy_four_runtime import options as s4_options
from china_stock_sim.ledger import LedgerService
from china_stock_sim.ledger.decision_evidence import verification_identity, verification_scope
from china_stock_sim.ledger.kernel import ledger_write_budget
from china_stock_sim.ledger.report_inputs import ReportDeferred
from china_stock_sim.ledger.store import read_snapshot
from china_stock_sim.market.contracts import aware_time
from china_stock_sim.market.service import MarketDataService
from china_stock_sim.market.storage import digest as market_digest
from china_stock_sim.reporting import delivery
from china_stock_sim.reporting.ledger import recover_ledger_report, write_ledger_report
from china_stock_sim.runtime.evening_timing import measure_run, measured_call
from china_stock_sim.runtime.recording import (
    invocation_location,
    record_backup_delivery_progress,
    stage,
    workflow_end_recordable,
)
from china_stock_sim.scheduler.planning import automatic_window, business_boundaries, plan_schedule
from china_stock_sim.scheduler.process import probe_process
from china_stock_sim.scheduler.state import (
    WorkflowJournal,
    capture_generation,
    final_capture_candidates,
    legacy_capture_generation,
)
from china_stock_sim.scheduler.workspace import writer_lock

SUCCESS = {'APPLIED', 'ALREADY_APPLIED', 'COMPLETE', 'READY', 'FROZEN', 'SKIPPED', 'UNCHANGED'}
STRATEGY_KEYS = {'S1': 's1', 'S1-LT': 's1_lt', 'LLM-Daily': 'llm'}
MANUAL_BACKUP_SLICE_SECONDS = 120
MIN_IDLE_VERIFY_SECONDS = 10
RENEWAL_INTERVAL_SECONDS = 300
FROZEN_TAIL_SLICE_SECONDS = 600
BACKUP_CHECKPOINT_RESERVE_SECONDS = 3
PLAN_TIME_RESERVE_SECONDS = 300
COLD_REPORT_SECONDS = 2900


def idle_delivery_seconds(remaining, pending):
    # Give each waiting archive a turn, bounded by the next financial deadline.
    return min(900, max(60, int(remaining / max(1, pending))))


def _remaining_requests_key(paused):
    """Use the same identities as the market request journal; timings are diagnostics."""
    fields = ('source', 'adapter', 'query', 'params')
    if not paused or any(not all(k in item for k in fields) for item in paused):
        return None
    return policy_digest(sorted({market_digest({k: item[k] for k in fields}) for item in paused}))


def _unfinished_pool(result):
    """Only lend another slice to actual candidate gaps and undelivered local work."""
    if (not result or result.get('state') != 'PARTIAL' or result.get('next_retry_at')
            or not result.get('request_counts', {}).get('budget_paused')
            or not result.get('request_counts', {}).get('succeeded')):
        return set()
    candidates = set(result.get('request', {}).get('candidates', ()))
    return {row['code'] for row in result.get('collection', {}).get('securities', ())
            if row['code'] in candidates and (row.get('prices') != 'READY'
                                               or row.get('event_coverage') != 'READY')}


def compact(value):
    """Operational journal references authoritative records instead of copying them."""
    keys = {'state', 'status', 'reason', 'reasons', 'completion', 'completion_status',
            'plan_id', 'session', 'target_session', 'account_id', 'backup_id', 'manifest',
            'requests_this_run', 'request_counts', 'next_retry_at', 'collection_guard', 'changed', 'exception_type', 'published',
            'accounting_status', 'valuation_status', 'budget_exhausted', 'cooldown',
            'target_close_required', 'target_close_witness', 'target_delivery_missing', 'pending_archive_count', 'deferred_historical_verifications'}
    keys.update({'week', 'restored', 'removed', 'market_archive_required', 'manifest_sha256'})
    keys.update({'failure_fingerprint', 'deterministic_failure', 'validation_metrics',
                 'verification_phase', 'verification_progress', 'run_budget_exhausted',
                 'restate_from', 'restate_through', 'transaction_phase', 'elapsed_ms',
                 'collection_state', 'collection_reason', 'directories_complete', 'directories_required',
                 'failure_code', 'blocker', 'advanced', 'progress_key', 'pages', 'source_cooldowns', 'source_status', 'last_progress_at',
                 'remaining_seconds', 'remaining_pdf_requests', 'remaining_pdf_bytes', 'remaining_market_requests',
                 'remaining_directory_requests', 'candidate_count', 'document_count', 'required_evidence', 'event_conflict_summary', 'event_conflict_checked_codes',
                 'directories_reused', 'remaining_batches', 'missing_documents', 'missing_windows',
                 'wake_condition', 'prewarm_state', 'prewarm_requests', 'prewarm_missing', 'disclosure_batches', 'disclosure_pdf_requests', 'disclosure_bytes'})
    if not isinstance(value, dict):
        return {'state': 'FAILED', 'reason': 'INVALID_STEP_RESULT'}
    return {k: v for k, v in value.items() if k in keys}


def _measured_model(*args, **kwargs):
    from china_stock_sim.strategies.llm_call import call_with_deadline
    return measured_call('model', call_with_deadline, *args, **kwargs)


class WorkflowApplication:
    due_reuse = None
    archive_candidate = False
    def __init__(self, settings, *, market=None, ledger=None, clock=None, test_mode=False,
                 data=None, strategy=None, execution=None, renderer=None, journal=None):
        self.settings, self.root = settings, settings.root
        self.clock = clock or (lambda: datetime.now(settings.timezone))
        self.market = market or MarketDataService(self.root)
        self.workflow_calendar = WorkflowCalendar()
        self.ledger = ledger or LedgerService(settings, market=self.market,
                                             clock=clock, test_mode=test_mode)
        self.data = data or WorkflowData(settings, market=self.market, ledger=self.ledger,
                                         clock=self.clock)
        self.strategy = strategy or StrategyApplication(settings, market=self.market,
            ledger=self.ledger, clock=clock, test_mode=test_mode, model_caller=_measured_model)
        self.execution = execution or ExecutionApplication(settings, market=self.market,
            ledger=self.ledger, clock=clock, test_mode=test_mode)
        self.days = LedgerWorkflow(settings, market=self.market, ledger=self.ledger,
                                    clock=self.clock)
        self.renderer = renderer or write_ledger_report
        self.journal = journal or WorkflowJournal(settings)
        self.run_id = None
        self.deadline = None
        self.steps = []
        self.observation_context = {}
        self._round_scopes = set()
        self.observing = False
        self.scheduled = False
        self.defer_backup = False
        self.archive_deadline = None
        self.planning_deadline = None
        self.continuation_units = []
        self.report_target = None
        self.current_backup_id = None

    def _now(self):
        return aware_time(self.clock()).astimezone(self.settings.timezone)

    def _observe(self, phase, function, *, session=None, target_session=None, account_id=None):
        if not self.observing:
            return function()
        if target_session and target_session != self.observation_context.get('target_session'):
            self._round_scopes.add(None)
        identity = {'session': session or self.observation_context.get('business_session'),
                    'target_session': target_session or self.observation_context.get('target_session'),
                    'account_id': account_id}
        self.journal.phase(self.run_id, phase, now=self._now(), state='RUNNING', **identity)
        try:
            began = monotonic()
            result = stage('workflow.' + phase, function, run_id=self.run_id, **identity)
        except Exception as exc:
            if phase == 'calendar':
                self._round_scopes.add(None)
            self.journal.phase(self.run_id, phase, now=self._now(), state='FAILED',
                               result=safe_error(exc), **identity)
            raise
        observed_result = stage_outcome(phase, result)
        status = observed_result.get('state', 'COMPLETE')
        state = ('SKIPPED' if status == 'SKIPPED' else 'COMPLETE' if status in SUCCESS
                 else 'FAILED' if status in {'FAILED', 'ERROR', 'INTEGRITY_ERROR', 'INVALID_INPUT'}
                 else 'WAITING')
        summary = compact(observed_result)
        if phase == 'plan' and status == 'FROZEN':
            summary['elapsed_ms'] = round((monotonic() - began) * 1000)
        if len(json.dumps(summary, ensure_ascii=False, default=str)) > 18000:
            summary = {key: summary[key] for key in ('state', 'completion', 'reason', 'next_retry_at',
                           'requests_this_run', 'request_counts', 'changed', 'budget_exhausted') if key in summary}
            summary['detail_truncated'] = True
            counts = {}
            for item in observed_result.get('reasons', []):
                reason = item.get('kind') if isinstance(item, dict) else None
                if isinstance(reason, str) and reason.isascii() and reason.isidentifier():
                    counts[reason] = counts.get(reason, 0) + 1
            summary['issue_counts'] = dict(sorted(counts.items(), key=lambda item: -item[1])[:8])
            if not counts and not summary.get('reason'):
                summary['reason'] = 'PHASE_DETAILS_TRUNCATED'
        self.journal.phase(self.run_id, phase, now=self._now(), state=state,
                           result=summary, **identity)
        return result

    @observed('calendar')
    def _schedule(self):
        now = self._now()
        if (type(self.market) is MarketDataService
                and getattr(self.market.calendar, "__func__", None) is MarketDataService.calendar):
            rows = self.workflow_calendar.rows(self.market, now)
        else:
            facts = self.market.calendar(knowledge_cutoff=now.isoformat())
            rows = facts.data if facts.ready else []
        config = self.settings.raw['schedule']
        plan = plan_schedule(self._now(), rows,
            daily_start=config['daily_start'], plan_cutoff=config['plan_cutoff'],
            awake_check_minutes=config['awake_check_minutes'])
        if self.observing:
            day, target = plan.get('completed_session'), plan.get('planning_target')
            scope = (day, target) if plan.get('state') == 'READY' and day and target and day < target else None
            self._round_scopes.add(scope)
            self.observation_context = {'business_session': day, 'target_session': target}
            self.journal.context(self.run_id, now=self._now(),
                                 **self.observation_context)
        return plan

    def _accounts(self):
        return self.ledger.list_accounts()

    @observed('recovery')
    def _due(self, account, schedule):
        if self.due_reuse is not None:
            return self.due_reuse.check(account, schedule)
        return self._calculate_due(account, schedule)

    def _calculate_due(self, account, schedule, *, checked=None):
        pending = self.ledger.workflow_status(account, through=schedule.get('completed_session'))
        start, end = pending.get('simulation_start_session'), schedule.get('completed_session')
        if not start or not end or start > end:
            return []
        if start not in schedule.get('trading_sessions', []):
            raise ValueError('观察起点的交易日历缺失，不能跳过历史账务')
        sessions = [d for d in schedule.get('trading_sessions', []) if start <= d <= end]
        boundaries = [d for d in (pending.get('restate_from'),
            *(o['target_session'] for o in pending['orders'])) if d and start <= d <= end]
        # Both accounting and valuation must have a continuous usable history.
        statements = {r['session']: r for r in pending['statements']}
        changes = (self.ledger.statement_input_changes(
            account, end, knowledge_cutoff=self._now().isoformat(),
            **({'reuse_dependencies': checked} if checked is not None else {}))
            if not self.observing or self._remaining() > 0 else {})
        if changes.get('affected_from'):
            boundaries.append(changes['affected_from'])
        for day in sessions:
            row = statements.get(day)
            if not row or row['accounting_status'] != 'COMPLETE' or row['valuation_status'] != 'FINAL':
                boundaries.append(day)
                break
        if not boundaries:
            return []
        return [d for d in sessions if d >= min(boundaries)]

    def inspect(self):
        schedule = self._schedule()
        rows = []
        for account in self._accounts():
            if account.get('strategy_id') == 'S4':
                continue
            identity = account['account_id']
            try:
                pending = self.ledger.workflow_status(identity, through=schedule.get('completed_session'))
                policy_current, enabled = False, False
                target = schedule.get('planning_target')
                if target:
                    policy = self.ledger.get_account_policy(identity, target)
                    name = policy['policy']['strategy_id']
                    definition = get_definition(name, self.settings)
                    policy_current = (policy['policy']['strategy_version'] == definition['strategy_version']
                        and policy['definition']['implementation_hash'] == definition['implementation_hash'])
                    key = STRATEGY_KEYS.get(name)
                    enabled = bool(key and self.settings.raw['strategies'][key]['enabled'])
                rows.append({'account_id': identity,
                    'simulation_start_session': pending['simulation_start_session'],
                    'due_sessions': self._calculate_due(identity, schedule),
                    'settled_through': pending['settled_through'],
                    'valued_through': pending['valued_through'],
                    'report_pending': pending['report_pending'],
                    'pending_orders': len(pending['orders']),
                    'strategy_enabled': enabled, 'policy_current': policy_current})
            except Exception as exc:
                rows.append({'account_id': identity, **safe_error(exc)})
        operational = (schedule['state'] == 'READY' and self.settings.raw['market']['enabled']
            and self.settings.raw['execution']['enabled'] and any(r.get('simulation_start_session')
                and r.get('policy_current') and r.get('strategy_enabled') for r in rows))
        optional = inspect_optional(self, schedule.get('planning_target'))
        return {'state': schedule['state'], 'read_only': True, 'workflow_implemented': True,
                'configured_for_forward_workflow': operational,
                'schedule': {k: v for k, v in schedule.items() if k != 'trading_sessions'},
                'automatic_execution': automatic_window(self._now(), self.settings.raw['schedule']),
                'accounts': rows, 'configuration': {
                    'scheduled_enabled': self.settings.raw['schedule']['enabled'],
                    'market_enabled': self.settings.raw['market']['enabled'],
                    'execution_enabled': self.settings.raw['execution']['enabled'],
                    'strategy_enabled': {k: v['enabled'] for k, v in
                                         self.settings.raw['strategies'].items()}},
                'journal': self.journal.summary(),
                **({'strategy_four': optional} if optional is not None else {})}

    def _remaining(self):
        tick = monotonic()
        end = getattr(self, 'invocation_ends_at', None)
        if end is not None:
            now = self._now()
            previous = getattr(self, 'last_budget_wall', getattr(self, 'invocation_started_at', now))
            # The awake clock can stop during macOS sleep. A backward clock must not
            # reopen a grant, including when S4 restores a previously saved sub-deadline.
            wall_left = max(0, (end - now).total_seconds()) if now >= previous else 0
            self.last_budget_wall = max(previous, now)
            self.invocation_deadline = min(getattr(self, 'invocation_deadline', float('inf')), tick + wall_left)
            self.deadline = min(self.deadline, self.invocation_deadline)
        if getattr(self, 'round_handoff_at', None) is not None:
            self.deadline = min(self.deadline, tick + max(0, (self.round_handoff_at - self._now()).total_seconds()))
        return max(0, self.deadline - tick)

    def _s4_work_reserve(self):
        """Keep a decision slice ahead of discretionary report and archive work."""
        cutoff = getattr(self, "s4_cutoff", None)
        if not self.scheduled or not cutoff or cutoff <= self._now():
            return 0
        retry = getattr(self, "s4_backup_retry_at", None)
        if retry and retry > self._now():
            return 0
        return min(60, max(0, (cutoff - self._now()).total_seconds()))

    def _backup_budget(self, *, prerequisite=False):
        remaining = max(0, self._remaining())
        if not self.scheduled:
            return min(remaining, MANUAL_BACKUP_SLICE_SECONDS)
        began, now = monotonic(), self._now()
        slice_seconds = getattr(self, 'delivery_slice_seconds', None)
        if slice_seconds is None:
            slice_seconds = FROZEN_TAIL_SLICE_SECONDS if getattr(self, 'frozen_archive_tail', False) else MANUAL_BACKUP_SLICE_SECONDS
        if self.archive_deadline is None or getattr(self, 'archive_slice_deadline', None) is None:
            self.archive_slice_deadline = began + slice_seconds
        horizons = []
        if getattr(self, 'invocation_ends_at', None) is not None:
            horizons.append(self.invocation_ends_at)
        # A previously idle slice may cross a financial boundary even when its
        # first priority check found no ready plan or known provider retry.
        tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        horizons.append(tomorrow)
        for clock in business_boundaries(self.settings.raw['schedule']):
            boundary = datetime.combine(now.date(), clock, now.tzinfo)
            if boundary > now:
                horizons.append(boundary)
        if self.archive_deadline is not None and getattr(self, 'archive_wall_deadline', None):
            horizons.append(self.archive_wall_deadline)
        if getattr(self, 's4_backup_retry_at', None) and self.s4_backup_retry_at > now:
            horizons.append(self.s4_backup_retry_at)
        if getattr(self, 's4_cutoff', None) and self.s4_cutoff > now:
            horizons.append(self.s4_cutoff)
        if self.planning_deadline and self.planning_deadline > now:
            horizons.append(self.planning_deadline)
        for step in self.steps:
            retry = step.get('next_retry_at')
            if retry and step.get('state') not in SUCCESS:
                due = aware_time(retry)
                if due > now:
                    horizons.append(due)
        self.archive_wall_deadline = min(horizons)
        stop = min(self.deadline, began + max(0, (self.archive_wall_deadline - now).total_seconds()))
        self.archive_deadline = min(stop, self.archive_deadline) if self.archive_deadline is not None else stop
        reserve = getattr(self, 'backup_checkpoint_reserve', BACKUP_CHECKPOINT_RESERVE_SECONDS)
        available = max(0, min(remaining, self.archive_deadline - began,
                               self.archive_slice_deadline - began) - reserve)
        if prerequisite:
            return min(30, available)
        if getattr(self, 'defer_backup', False) or getattr(self, 'evening_finance_pending', False):
            return 0
        return max(0, min(available, remaining - self._s4_work_reserve() - reserve))

    def _archive_first_unit_window(self):
        from china_stock_sim.ledger.backup_verification import first_unit_window

        if not self.scheduled or self.archive_deadline is None:
            return nullcontext()
        ordinary = getattr(self, 'delivery_slice_seconds', None)
        if ordinary is None:
            ordinary = (FROZEN_TAIL_SLICE_SECONDS if getattr(self, 'frozen_archive_tail', False)
                        else MANUAL_BACKUP_SLICE_SECONDS)
        reserve = getattr(self, 'backup_checkpoint_reserve', BACKUP_CHECKPOINT_RESERVE_SECONDS)
        return first_unit_window(max(0, ordinary - reserve), self.archive_deadline - reserve)

    def _sealed_manifest_stamp(self, identity):
        from china_stock_sim.ledger.backup_links import owned_regular
        from china_stock_sim.ledger.document_objects import file_identity

        try:
            return file_identity(owned_regular(self.root, f'data/backups/ledger/{identity}/manifest.json'))
        except (OSError, ValueError):
            return None

    def _checkpointed_slice_tail(self, identity, available):
        # A previous unit's elapsed time is an admission estimate, never a permanent
        # minimum. Only yield the near-empty tail that just saved this exact cursor.
        previous = getattr(self, '_primary_archive_pause', None)
        if previous is None or previous[:3] != (self.run_id, identity, self.archive_slice_deadline):
            return False
        progress = previous[3]
        required = progress.get('required_unit_ms')
        commit = progress.get('checkpoint_ms')
        wall = progress.get('slice_elapsed_ms')
        active = progress.get('unit_active_ms')
        size = progress.get('checkpoint_root_bytes')
        if (any(type(n) is not int or n <= 0 for n in (required, commit, wall, size))
                or size > 32768 or not isinstance(active, dict)
                or any(type(n) is not int or n < 0 for n in active.values())
                or available * 1000 >= min(required, commit)):
            return False
        reserve = getattr(self, 'backup_checkpoint_reserve', BACKUP_CHECKPOINT_RESERVE_SECONDS)
        ordinary = max(0, self.delivery_slice_seconds - reserve) * 1000
        # Keep the existing first-unit extension available to large indivisible units.
        # Include the observed non-unit work; a short grant alone is not a reason to yield.
        if required + max(0, wall - sum(active.values())) >= ordinary:
            return False
        from china_stock_sim.ledger.backup_verification import _progress_path

        try:
            path = _progress_path(self.root, identity)
            with path.open('rb') as stream:
                raw = stream.read(size + 1)
            unchanged = (len(raw) == size and hashlib.sha256(raw).hexdigest() == progress.get('checkpoint_digest'))
        except (OSError, ValueError):
            return False
        if (not unchanged or previous[4] is None or self._sealed_manifest_stamp(identity) != previous[4]
                or not validator_sources.release_current()):
            return False
        self._primary_archive_pause = None
        return True

    def _verify_backup(self, backup_id, *, prerequisite=False):
        # A restore point is identified by its capture, independently of this round's calendar.
        self._round_scopes.add(None)
        budget = self._backup_budget(prerequisite=prerequisite)
        with (nullcontext() if prerequisite else self._archive_first_unit_window()):
            result = self.ledger.verify_backup_step(backup_id, budget_seconds=budget)
        elapsed = (result.get('verification_progress') or {}).get('checkpoint_seconds')
        milliseconds = (result.get('verification_progress') or {}).get('checkpoint_ms')
        if type(milliseconds) is int:
            elapsed = milliseconds / 1000
        if isinstance(elapsed, (float, int)) and elapsed > 0:
            self.backup_checkpoint_reserve = max(BACKUP_CHECKPOINT_RESERVE_SECONDS, elapsed)
        if result.get('state') == 'READY' and isinstance(self.ledger,LedgerService):
            validator_sources.require_current()
            result = {**result, 'verification_rules_digest':policy_digest(validator_sources.sealed_rules())}
        if (result.get('state') == 'READY' and self.observing and self.scheduled
                and hasattr(self.journal, 'archive_progress')):
            if callable(getattr(self.journal, 'record_archive_verification', None)):
                self.journal.record_archive_verification(backup_id, self._now(), result, self.run_id)
            else:
                self.journal.archive_progress(backup_id, self._now(), result)
        return result

    def _target_archive_scope(self, business):
        target, day = business.get('target_session'), business.get('session')
        if not target or not day or not callable(getattr(self.journal, 'read_current', None)):
            return {}
        scope = self.journal.read_current().get('evenings', {}).get(target, {})
        return scope if scope.get('session') == day else {}

    def _pending_target_archives(self, scope):
        if not scope.get('expected_captures'):
            return []
        expected, captured = scope['expected_captures'], scope.get('deliveries', {})
        open_captures = {key for key in set(expected) | set(captured) if key not in expected
                         or key not in captured or captured[key].get('versions') != expected[key].get('versions')
                         or not (captured[key].get('sealed_at') or captured[key].get('seal_confirmed_at'))}
        rules = policy_digest(validator_sources.sealed_rules())
        final_ids = final_capture_candidates(scope)
        if not any((proof := (captured.get(key, {}).get('verification_receipt') or {})).get('state') == 'READY'
                   and proof.get('backup_id') == key and proof.get('verification_rules_digest') == rules
                   for key in final_ids):
            open_captures.update(final_ids or expected)
        return sorted(open_captures)

    def _target_close(self, business, scope):
        if (business.get('state') != 'COMPLETE' or not scope.get('expected_captures')
                or self._pending_target_archives(scope)):
            return {'state': 'PENDING', 'reason': 'TARGET_CAPTURE_OBLIGATIONS_PENDING'}
        from china_stock_sim.application.workflow_delivery_evidence import (
            delivery_evidence,
            necessary_run_end,
            options,
        )

        evidence = delivery_evidence(self.settings, business['session'], business['target_session'], self._now())
        if not evidence.get('complete') or not evidence.get('coverage_complete') or evidence.get('pending_count') != 0:
            if (evidence.get('reason') == 'ACCOUNT_EVIDENCE_INCOMPLETE'
                    and len(self.settings.accounts) == 3 and not options(self.settings)):
                return {'state': 'THREE_ACCOUNT_WORKFLOW'}
            from china_stock_sim.ledger.backup_links import owned_regular
            missing = list(evidence.get('missing') or ())
            for identity in scope['expected_captures']:
                try:
                    path = owned_regular(self.root, f'data/backups/ledger/{identity}/manifest.json')
                    if path.is_file():
                        continue
                except (OSError, ValueError):
                    pass
                missing.append('manifest:' + identity)
            return {'state': 'PENDING', 'reason': evidence.get('reason') or 'TARGET_DELIVERY_EVIDENCE_UNAVAILABLE',
                    'missing': missing}
        identity = evidence.get('verified_capture_id')
        proof = evidence.get('verified_capture_receipt') or {}
        stored = (scope.get('deliveries', {}).get(identity, {}).get('verification_receipt') or {})
        if not identity or not proof or any(stored.get(k) != v for k, v in proof.items()):
            return {'state':'PENDING', 'reason':'TARGET_CLOSE_EVIDENCE_CHANGED'}
        generation = capture_generation(scope, identity)
        witness = {'session': business['session'], 'target_session': business['target_session'],
                   'verified_capture_id': identity, 'delivery_generation': evidence['generation'],
                   'capture_generation': generation}
        needs_end = {'state':'NEEDS_END','witness':witness}
        previous = scope.get('last_necessary_run') or {}
        if previous.get('delivery_generation'):
            if any(previous.get(k) != v for k, v in witness.items()):
                return needs_end
        try:
            if not previous.get('delivery_generation') and previous.get('capture_generation') not in {
                    generation, legacy_capture_generation(scope),
                    legacy_capture_generation(scope, previous.get('finished_at'))}:
                return needs_end
            if (aware_time(previous['finished_at']) >= aware_time(evidence['ready_after'])
                    and aware_time(necessary_run_end(self.root, previous, evidence=evidence)) >= aware_time(evidence['ready_after'])):
                return {'state':'WITNESSED'}
        except (ValueError, KeyError, TypeError, OSError):
            pass
        return needs_end

    def _needs_target_process_end(self, business, scope):
        return self._target_close(business, scope)['state'] == 'NEEDS_END'

    def _turn_to_current_capture(self, business, scope, deferred):
        if not scope:
            return
        target_ids = set(scope.get('expected_captures', {})) | set(scope.get('deliveries', {}))
        now = self._now()
        available = []
        for row in self.ledger.pending_workflow_backups():
            identity = row['backup_id']
            if identity not in target_ids or identity in deferred:
                continue
            task = self.journal.get_task('backup-finish:' + identity) or {}
            retry = task.get('next_retry_at')
            if ((not retry or aware_time(retry) <= now) and
                    (task.get('result') or {}).get('reason') != 'CAPTURED_BACKUP_UNAVAILABLE' and
                    row.get('reason') != 'CAPTURED_BACKUP_UNAVAILABLE'):
                available.append(row)
        if not available or self._backup_budget() <= 0:
            return
        result = self._observe('backup', lambda: self._finish_pending_backup(available, business['session'], rotate_target=True),
                               session=business['session'], target_session=business['target_session'])
        if (result.get('state') not in SUCCESS and not result.get('advanced')
                and not (result.get('verification_progress') or {}).get('units_this_call')):
            # _finish_pending_backup offers every eligible item unless the financial window closes.
            # Do not keep reopening the same blocked set inside this physical call.
            deferred.update(row['backup_id'] for row in available)
        return result

    def _verify_sealed_deliveries(self, business):
        result = self._run_archive_verifications(business)
        if result.get('state') == 'COMPLETE' and not result.get('target_close_required'):
            scope = self._target_archive_scope(result)
            pending = self._pending_target_archives(scope)
            if pending:
                return {**result, 'state': 'PARTIAL', 'reason': 'TARGET_ARCHIVE_DELIVERY_PENDING',
                        'pending_archive_count': len(pending)}
            if scope:
                close = self._target_close(result, scope)
                if close['state'] == 'NEEDS_END':
                    if not workflow_end_recordable(self.root):
                        return {**result, 'state': 'PARTIAL', 'reason': 'TARGET_PROCESS_END_UNOBSERVED',
                                'pending_archive_count': 1}
                    return {**result, 'target_close_required': True, 'target_close_witness': close['witness']}
                if close['state'] == 'PENDING':
                    return {**result, 'state':'PARTIAL', 'reason':close['reason'],
                            'target_delivery_missing':close.get('missing', []), 'pending_archive_count':max(1,len(close.get('missing', [])))}
        return result

    def _weekly_drill(self, business):
        now = self._now()
        if (now.weekday() < 5 or business.get('state') != 'COMPLETE'
                or business.get('target_close_required') or self.evening_finance_pending
                or not isinstance(self.ledger, LedgerService)):
            return business
        week = now.strftime('%G-W%V')
        key = 'backup-weekly:' + week
        prior = self.journal.get_task(key) or {}
        if prior.get('state') == 'COMPLETE':
            return business
        scope = self._target_archive_scope(business)
        final = final_capture_candidates(scope)
        if len(final) != 1 or self._pending_target_archives(scope):
            return business
        identity = next(iter(final))
        if (self.ledger.pending_workflow_backups() or self._remaining() < 60
                or self._finance_can_advance(self._schedule(), [a.id for a in self.settings.accounts])):
            return business
        self.delivery_slice_seconds = 900
        self.archive_slice_deadline = monotonic() + self.delivery_slice_seconds
        budget = self._backup_budget()
        if budget < 30:
            return business
        journal = self.journal.read_current()
        tasks = journal['tasks']
        verified = {}
        for evening in journal.get('evenings', {}).values():
            for bid, record in evening.get('deliveries', {}).items():
                proof = record.get('verification_receipt') or {}
                if (proof.get('state') == 'READY' and proof.get('backup_id') == bid
                        and record.get('verified_at') and (record.get('sealed_at') or record.get('seal_confirmed_at'))):
                    verified[bid] = proof.get('manifest_sha256')
        protected = set(scope['expected_captures'])
        for name, task in tasks.items():
            if task.get('state') not in SUCCESS:
                bid = (task.get('result') or {}).get('backup_id')
                if bid:
                    protected.add(bid)
                if name.startswith(('backup-finish:', 'backup-verify:')):
                    protected.add(name.split(':', 1)[1])
        outcome = self._step(key, lambda: stage('backup.weekly', lambda:
            self.ledger.weekly_backup_check(identity, week=week, budget_seconds=budget, protected=protected, verified=verified),
            run_id=self.run_id, backup_id=identity, session=business['session']))
        if outcome.get('state') not in SUCCESS:
            return {**business, 'state': 'PARTIAL', 'reason': outcome.get('reason') or 'WEEKLY_CHECK_PENDING'}
        return business

    def _run_archive_verifications(self, business):
        if not callable(getattr(self.journal, 'pending_archive_verifications', None)):
            return business
        sealed_this_run = any(step['step'].startswith('backup-finish:') and step.get('state') == 'COMPLETE'
                              for step in self.steps)
        blocked = [step for step in self.steps if step.get('state') not in SUCCESS]
        external_wait = bool(blocked and all(
            self._closed_model_target(step, business.get('target_session')) if step.get('state') == 'MODEL_FAILED'
            else self._external_account_wait(step) and step.get('next_retry_at')
            and aware_time(step['next_retry_at']) > self._now() for step in blocked))
        archive_only = ((business.get('reason') == 'ARCHIVE_INPUTS_CURRENT' or external_wait)
                        and not getattr(self,'evening_finance_pending',False) and not getattr(self,'defer_backup',False))
        if business.get('state') != 'COMPLETE' and not sealed_this_run and not archive_only:
            return business
        candidates = self.journal.pending_archive_verifications(business.get('target_session'), self._now())
        if not candidates:
            return business
        scope = self._target_archive_scope(business)
        current_ids = set(scope.get('expected_captures', {})) | set(scope.get('deliveries', {}))
        unsealed = {r['backup_id'] for r in self.ledger.pending_workflow_backups()}
        candidates = [identity for identity in candidates if identity not in unsealed]
        if not candidates:
            return business
        self.delivery_slice_seconds = (idle_delivery_seconds(self._remaining(), len(candidates))
                                       if business.get('state') == 'COMPLETE'
                                       and self.current_backup_id not in candidates
                                       else MANUAL_BACKUP_SLICE_SECONDS)
        stop = monotonic() + self.delivery_slice_seconds
        if business.get('state') == 'COMPLETE' or getattr(self, 'archive_slice_deadline', None) is None:
            self.archive_slice_deadline = stop
        else:
            self.archive_slice_deadline = min(stop, self.archive_slice_deadline)
        results = []
        final_ids = final_capture_candidates(scope)
        deferred_captures = set()
        last_counts = {}
        initial_guard=self._collection_guard() if isinstance(self.ledger,LedgerService) else None
        def finance_idle():
            current=self._schedule()
            if (current.get('planning_target')!=business.get('target_session') or
                    current.get('completed_session')!=business.get('session')):
                return False
            if initial_guard is not None:
                now_guard=self._collection_guard()
                if not now_guard or any(initial_guard[k]!=now_guard[k] for k in ('db','wal','validator')):
                    return False
                if any(initial_guard['cursor'].get(k)!=v for k,v in now_guard['cursor'].items() if k!='cutoff'):
                    return False
            return not self._finance_can_advance(current,[a.id for a in self.settings.accounts])
        # A fresh slice may continue only within this invocation's finite horizon.
        # Re-read due boundaries before each renewal. A completed or unsuccessful
        # attempt leaves the rotation, genuinely advanced work goes to its tail.
        # A long idle allowance can yield early. Keep the rotation limit
        # independent of that extension while still bounding rapid retries.
        renewals = int(max(0, self._remaining()) // min(RENEWAL_INTERVAL_SECONDS, self.delivery_slice_seconds))
        # A registered capture needs its own seal, including every superseded revision.
        # As long as that work progresses, defer optional checks of already sealed revisions.
        declared = scope.get('expected_captures', {})
        versioned = {key for key, row in declared.items() if row.get('versions')}
        current_open = unsealed & versioned
        def recheck_after_closure():
            latest = self._target_archive_scope(business)
            if business.get('state') != 'COMPLETE' and latest and not self._pending_target_archives(latest):
                self.continuation_units.append(['target-archive-complete', business['target_session'], capture_generation(latest)])
                return True
            return False

        if current_open:
            if self.archive_deadline is not None:
                self.archive_slice_deadline = min(self.archive_deadline, monotonic() + self.delivery_slice_seconds)
            last_progress = {}
            for _ in range(renewals + len(current_open) + 1):
                if not finance_idle() or self._backup_budget() <= 0:
                    return business
                attempted = self._turn_to_current_capture(business, scope, deferred_captures)
                if not attempted:
                    break
                key = attempted.get('backup_id')
                if key:
                    progress = attempted.get('verification_progress') or {}
                    cursor = (progress.get('phase'), progress.get('units_completed'), progress.get('checkpoint_digest'))
                    if (attempted.get('state') in SUCCESS or not progress.get('units_this_call')
                            or last_progress.get(key) == cursor):
                        deferred_captures.add(key)
                    last_progress[key] = cursor
                if not getattr(self, 'archive_deadline', None):
                    break
                self.archive_slice_deadline = min(self.archive_deadline, monotonic() + self.delivery_slice_seconds)
            else:
                return business  # The same invocation may renew only through a real continuation.
            scope = self._target_archive_scope(business)
            unsealed = {row['backup_id'] for row in self.ledger.pending_workflow_backups()}
            candidates = [key for key in self.journal.pending_archive_verifications(business.get('target_session'), self._now())
                          if key not in unsealed]
            final_ids = final_capture_candidates(scope)
            if not (unsealed & versioned) and recheck_after_closure():
                return business
        required = final_ids.intersection(self._pending_target_archives(scope)) if versioned else set()
        pending = sorted(candidates, key=lambda key: (key not in required, key not in current_ids))
        close_checked = False
        yield_to_finance = False
        for position, identity in enumerate(pending):
            if current_ids and not close_checked and workflow_end_recordable(self.root):
                close = self._target_close(business, self._target_archive_scope(business))
                if close['state'] == 'NEEDS_END':
                    return {**business, 'target_close_required': True, 'target_close_witness': close['witness'],
                            'archive_verifications': results,
                            'deferred_historical_verifications': len(set(pending) - current_ids)}
                close_checked = True
            historic_turn = bool(scope.get('expected_captures') and identity not in current_ids)
            if historic_turn and not finance_idle():
                yield_to_finance = True
                break
            available = self._backup_budget()
            if available <= 0:
                break
            if (self.scheduled and business.get('state') == 'COMPLETE' and identity not in required
                    and identity not in current_ids and identity != self.current_backup_id
                    and available < MIN_IDLE_VERIFY_SECONDS):
                break
            if self._checkpointed_slice_tail(identity, available):
                stage('backup.checkpoint_handoff', lambda: {'state': 'SKIPPED', 'reason': 'CURRENT_SLICE_CHECKPOINTED'},
                      run_id=self.run_id, session=business.get('session'), backup_id=identity)
                continue
            try:
                check = stage('backup.verify_delivery', lambda: self._verify_backup(identity),
                              run_id=self.run_id, session=business.get('session'), backup_id=identity)
            except Exception as exc:
                check = safe_error(exc)
            record_backup_delivery_progress(check, run_id=self.run_id, backup_id=identity)
            state = check['state']
            if state == 'READY' and identity in final_ids:
                close_checked = False
                if identity in required and recheck_after_closure():
                    return {**business, 'archive_verifications': [*results, {'backup_id': identity, 'state': state}]}
                required.clear()
            advanced = renew = False
            if state != 'READY':
                progress = check.get('verification_progress') or {}
                count = progress.get('units_completed')
                advanced = (check.get('reason') == 'BACKUP_VERIFICATION_BUDGET_EXHAUSTED'
                            and type(count) is int and count > last_counts.get(identity, -1)
                            and progress.get('units_this_call', 0) > 0)
                retry = None if advanced else self._now() + timedelta(minutes=self.settings.raw['schedule'].get('retry_minutes',15))
                self.journal.record_archive_verification(identity, self._now(), check, self.run_id, next_retry_at=retry)
                if advanced:
                    last_counts[identity] = count
                    renew = renewals > 0 and type(progress.get('checkpoint_ms')) is int
            window_open = (not getattr(self, 'evening_finance_pending', False) and getattr(self, 'archive_wall_deadline', None)
                           and self._now() < self.archive_wall_deadline
                           and self._remaining() > getattr(self, 'backup_checkpoint_reserve', BACKUP_CHECKPOINT_RESERVE_SECONDS))
            validator_changed = check.get('reason') == 'BACKUP_VALIDATOR_RELEASE_CHANGED'
            if (renew or historic_turn) and not validator_changed and window_open:
                yield_to_finance = not finance_idle()
                if not yield_to_finance:
                    self.archive_slice_deadline = min(self.archive_deadline, monotonic() + self.delivery_slice_seconds)
                    turned = historic_turn and self._turn_to_current_capture(business, scope, deferred_captures)
                    if turned:
                        close_checked = False
                        yield_to_finance = not finance_idle()
                        self.archive_slice_deadline = min(self.archive_deadline, monotonic() + self.delivery_slice_seconds)
                    if renew and not yield_to_finance:
                        if identity in required:
                            pending.insert(position + 1, identity)
                        else:
                            pending.append(identity)
                        renewals -= 1
            if advanced and (identity not in pending[len(results)+1:] or yield_to_finance):
                self.continuation_units.append(['backup-verify:'+identity, count, check.get('verification_phase')])
            results.append({'backup_id':identity,'state':state})
            if yield_to_finance or check.get('reason')=='BACKUP_VALIDATOR_RELEASE_CHANGED':
                break
        if results:
            latest = {item['backup_id']:item for item in results}
            results=list(latest.values())
        if not results:
            return business
        if any(result['state'] != 'READY' for result in results):
            if (business.get('state') == 'COMPLETE' and not yield_to_finance
                    and not getattr(self, 'evening_finance_pending', False)
                    and getattr(self, 'archive_wall_deadline', None) and self._now() < self.archive_wall_deadline):
                # A verification slice must have time left after its durable checkpoint.
                business = {**business, 'archive_continuation_reserve': getattr(
                    self, 'backup_checkpoint_reserve', BACKUP_CHECKPOINT_RESERVE_SECONDS)}
            business = {**business, 'state': 'PARTIAL', 'reason': 'ARCHIVE_DELIVERY_VERIFICATION_PENDING'}
        return {**business, 'archive_verifications': results}

    def _data_budget(self):
        remaining = self._remaining()
        if self.planning_deadline is not None:
            available = (self.planning_deadline - self._now()).total_seconds() - PLAN_TIME_RESERVE_SECONDS
            remaining = min(remaining, max(0, available))
        return int(min(remaining, self.settings.raw['market']['max_active_collection_seconds']))

    def _step(self, key, function, *, cooldown=True, fingerprint=None):
        now = self._now()
        prior = self.journal.get_task(key)
        fingerprint_function = fingerprint if callable(fingerprint) else None
        fingerprint = fingerprint_function() if fingerprint_function and self._remaining() > 0 else fingerprint
        if callable(fingerprint):
            fingerprint = None
        previous = prior.get('result', {}) if prior else {}
        if (fingerprint and previous.get('deterministic_failure')
                and previous.get('failure_fingerprint') == fingerprint):
            result = {'state': 'FAILED', 'reason': 'UNCHANGED_DETERMINISTIC_FAILURE',
                      'failure_fingerprint': fingerprint, 'deterministic_failure': True,
                      'exception_type': previous.get('exception_type')}
            self.steps.append({'step': key, **result})
            return result
        changed_failure = (fingerprint and previous.get('deterministic_failure')
                           and previous.get('failure_fingerprint') != fingerprint)
        if (cooldown and not fingerprint_function and not changed_failure and prior and prior.get('next_retry_at')
                and aware_time(prior['next_retry_at']) > now):
            result = {'state': 'WAITING', 'reason': 'RETRY_COOLDOWN',
                      'next_retry_at': prior['next_retry_at'], 'cooldown': True}
            self.steps.append({'step': key, **result})
            return result
        if self._remaining() <= 0:
            result = {'state': 'WAITING', 'reason': 'RUN_BUDGET_EXHAUSTED', 'budget_exhausted': True}
            self.steps.append({'step': key, **result})
            return result
        self.journal.step(self.run_id, key, now=now, state='RUNNING', result={})
        try:
            with verification_scope(self.settings.root, persist=True) as checks:
                written = checks.get('receipts_written', 0)
                try:
                    result = function()
                except ReportDeferred as exc:
                    result = safe_error(exc)
                    if exc.reason == 'REPORT_BUDGET_EXHAUSTED' and checks.get('receipts_written', 0) > written:
                        result['advanced'] = True
                    if getattr(exc, 'progress_key', None):
                        result.update(advanced=True, progress_key=exc.progress_key)
        except Exception as exc:
            result = safe_error(exc)
        if fingerprint and result.get('state') in {'FAILED', 'ERROR', 'INTEGRITY_ERROR', 'INVALID_INPUT'}:
            deterministic = (result.get('exception_type') in {
                'OverflowError', 'RecursionError', 'TypeError', 'KeyError', 'AssertionError'}
                or result.get('reason') in {'INTEGRITY_ERROR', 'INVALID_INPUT', 'RECORD_TOO_LARGE'})
            if deterministic:
                after = fingerprint_function() if fingerprint_function else fingerprint
                if after == fingerprint:
                    result = {**result, 'deterministic_failure': True, 'failure_fingerprint': fingerprint}
                else:
                    result = {**result, 'failure_input_changed': True,
                              'input_at_start': fingerprint, 'input_at_finish': after}
        status = result.get('state', 'FAILED')
        state = ('COMPLETE' if status in SUCCESS else 'FAILED' if status in {
            'FAILED', 'ERROR', 'INTEGRITY_ERROR', 'INVALID_INPUT'} else 'WAITING')
        retry = result.get('next_retry_at') if state in {'WAITING', 'FAILED'} else None
        if retry and aware_time(retry) <= self._now():
            retry = None
        progress = result.get('verification_progress') or {}
        # A durable weekly checkpoint can resume after releasing the writer.
        # Never spin on repeated progress, a failed drill or a provider retry.
        weekly = key.startswith('backup-weekly:')
        old_count = (previous.get('verification_progress') or {}).get('units_completed', 0)
        count = progress.get('units_completed')
        weekly_advanced = (weekly and status == 'WAITING' and result.get('reason') == 'WEEKLY_CHECK_PENDING'
                           and result.get('backup_id') and progress.get('units_this_call', 0) > 0
                           and type(count) is int and count > 0
                           and (previous.get('backup_id') != result.get('backup_id')
                                or (type(old_count) is int and count > old_count)))
        saved_archive_cursor = self.scheduled and (
            weekly_advanced
            or result.get('reason') == 'BACKUP_ARCHIVE_IN_PROGRESS' and progress.get('units_this_call', 0) > 0
            or (key.startswith('backup:') and result.get('reason') == 'BACKUP_CAPTURED_PENDING'
                and result.get('advanced') is True))
        if self.scheduled and progress.get('units_this_call', 0) > 0 and (
                not weekly or (weekly_advanced and not retry)):
            self.continuation_units.append([key, count, result.get('verification_phase')])
        if self.scheduled and result.get('advanced') and result.get('reason') == 'REPORT_BUDGET_EXHAUSTED':
            self.continuation_units.append([key, 'report', result.get('progress_key') or self._versions()])
        if self.scheduled and state == 'COMPLETE' and previous.get('state') not in SUCCESS:
            if key.startswith(('settle:', 'plan:', 'backup-finish:')):
                self.continuation_units.append([key, result.get('plan_id') or result.get('backup_id') or status])
        window_reserved = (key.startswith(('backup:', 'backup-finish:'))
                           and result.get('reason') == 'BACKUP_WINDOW_RESERVED')
        if state in {'WAITING', 'FAILED'} and not retry and not saved_archive_cursor and not window_reserved and not result.get('advanced') and not result.get('failure_input_changed'):
            retry = (self._now() + timedelta(minutes=self.settings.raw['schedule'].get(
                'retry_minutes', 15))).isoformat()
        summary = compact(result)
        self.journal.save_task(key, now=self._now(), state=state, result=summary,
                               next_retry_at=retry, run_id=self.run_id)
        self.steps.append({'step': key, **summary})
        return result

    def _failure_fingerprint(self, account, day, action):
        """Only known, scoped dependencies may suppress a deterministic repeat."""
        fingerprinter = getattr(self.market, 'statement_input_fingerprint', None)
        if not callable(fingerprinter) or self._remaining() <= 0:
            return None
        try:
            from hashlib import sha256

            from china_stock_sim.common.validator_sources import installed_identity

            ledger_guard = self.ledger.workflow_due_guard(account)
            if not ledger_guard:
                return None
            inputs = self.ledger.required_market_inputs(account, day)
            if (self.ledger.get_plan_header(account, target_session=day) or self.ledger.positions(account, day)
                    or any(inputs[key] for key in ('holdings', 'pending_orders', 'pending_actions'))):
                # Execution originals, historical lots and action dates can reach beyond an
                # ordinary statement projection. Their incomplete identities cannot suppress a retry.
                return None
            cutoff = self._now().isoformat()
            calendar = fingerprinter('calendar', {'knowledge_cutoff': cutoff})
            if calendar.get('state') != 'READY':
                return None
            rule_hash = sha256((self.settings.root / 'configs/execution_rules.toml').read_bytes()).hexdigest()
            origin = installed_identity()
            if self.ledger.workflow_due_guard(account) != ledger_guard:
                return None
            return policy_digest({'account_id': account, 'session': day, 'action': action,
                'ledger_guard': ledger_guard, 'calendar': calendar['fingerprint'],
                'fees': self.settings.raw['fees'], 'execution': self.settings.raw['execution'],
                'rules_hash': rule_hash, 'implementation': origin})
        except Exception:
            return None

    @observed('data')
    def _collect(self, day, accounts, target, download, *, suffix='', historical=False):
        if self.due_reuse is not None:
            self.due_reuse.invalidate()
        if not self.settings.raw['market']['enabled']:
            return {'state': 'SKIPPED', 'reason': 'MARKET_DISABLED_CACHE_ONLY'}
        reusable = (self.scheduled and type(self.data) is WorkflowData
                    and callable(getattr(self.ledger, 'revision_state', None)))
        def revision_guard():
            return [self.ledger.revision_state(a) for a in accounts]
        def pool_rows():
            return ([] if historical else [self.market.pool(d, knowledge_cutoff=self._now().isoformat())
                     for d in dict.fromkeys((day, target or day))])
        def scope_key(rows):
            return [(p.state, tuple(p.observation_ids)) for p in rows]
        fast_key = 'delivery-inputs:' + day + ':' + str(target)
        def input_identity():
            return policy_digest([accounts, self.settings.raw['market'], target, revision_guard()])
        fast = (reusable and self.archive_candidate and isinstance(self.ledger, LedgerService)
                and not historical and not suffix and target)
        try:
            if fast:
                saved = (self.journal.get_task(fast_key) or {}).get('result') or {}
                if (saved.get('proof') and saved.get('identity') == input_identity()
                        and self._archive_inputs_current(saved['proof'], day, target, accounts)):
                    return {'state': 'COMPLETE', 'completion': True, 'reason': 'ARCHIVE_INPUTS_CURRENT',
                            'changed': False, 'requests_this_run': 0}
            before = revision_guard() if reusable else None
            pools = pool_rows()
            codes = sorted({r['code'] for pool in pools if pool.ready for r in pool.data['selected']})
            candidates = codes if codes or historical else None
            scope = self.data.build_request(day, accounts, target_session=target, candidates=candidates,
                                            include_indices=not historical, historical=historical)
            fingerprint = policy_digest({'request': asdict(scope['request']),
                'pools': [{'state': p.state, 'observation_ids': list(p.observation_ids)} for p in pools]})
        except Exception as exc:
            failure = safe_error(exc)
            return self._step('data-scope:' + day, lambda: failure)
        # A changed pool, new account or longer future policy changes scope even after
        # a prior month-end task completed; frozen pool selection is still reused.
        def collect():
            if reusable:
                if before != revision_guard() or scope_key(pools) != scope_key(pool_rows()):
                    return {'state': 'WAITING' if suffix.endswith(':rebuild') else 'SKIPPED',
                            'reason': 'COLLECTION_SCOPE_CHANGED'}
                budget = self._data_budget()
                if suffix == ':pool-continuation':
                    budget = min(budget, MANUAL_BACKUP_SLICE_SECONDS,
                                 int(max(0, self._remaining() - PLAN_TIME_RESERVE_SECONDS)))
                elif self.archive_candidate and not historical and not suffix and getattr(self, 's4_cutoff', None):
                    # Return to account-specific eligibility checks between shared collection slices.
                    budget = min(budget, MANUAL_BACKUP_SLICE_SECONDS)
                result = self.data.collect_scope(scope, download=download, budget_seconds=budget,
                                                 historical=historical, automatic=True)
            else:
                result = self.data.collect(day, accounts, download=download, target_session=target,
                    candidates=candidates, budget_seconds=self._data_budget(), include_indices=not historical,
                    historical=historical, automatic=self.scheduled)
            issues = [{'kind': 'POOL_QUERY_UNAVAILABLE', 'state': pool.state,
                       'issues': list(pool.issues)} for pool in pools if not pool.ready]
            if issues:
                result = {**result, 'state': 'PARTIAL', 'completion': False,
                          'reasons': [*result.get('reasons', []), *issues]}
            return result
        key = 'data:' + day + ':' + fingerprint + suffix
        if reusable and not suffix and not historical and self.archive_candidate:
            prior = self.journal.get_task(key) or {}
            proof = prior.get('result', {}).get('collection_guard')
            if (prior.get('state') == 'COMPLETE' and prior['result'].get('completion') is True
                    and proof and self._archive_inputs_current(proof, day, target, accounts)):
                return {'state': 'COMPLETE', 'completion': True, 'reason': 'ARCHIVE_INPUTS_CURRENT',
                        'changed': False, 'requests_this_run': 0}
        def collect_with_guard():
            result = collect()
            collection = result.get('collection') or {}
            paused = [issue for issue in collection.get('issues', ()) if issue.get('kind') == 'BUDGET_PAUSED']
            if self.scheduled and download and paused and result.get('requests_this_run') and not result.get('next_retry_at'):
                # A different remaining request range proves that the previous slice advanced.
                token = _remaining_requests_key(paused)
                previous = self.journal.get_task(key) or {}
                if token and previous.get('result', {}).get('progress_key') != token:
                    result = {**result, 'advanced': True, 'progress_key': token}
                    self.continuation_units.append([key, token])
            if reusable and download and result.get('completion') and not suffix and not historical:
                guard = self._collection_guard()
                if guard:
                    if fast:
                        self.journal.save_task(fast_key, now=self._now(), state='COMPLETE',
                                               result={'proof': guard, 'identity': input_identity()})
                    return {**result, 'collection_guard': guard}
            return result
        outcome = self._step(key, collect_with_guard)
        if outcome.get('reason') == 'COLLECTION_SCOPE_CHANGED' and not suffix.endswith(':rebuild'):
            return self._collect(day, accounts, target, download, suffix=suffix + ':rebuild',
                                 historical=historical)
        return outcome

    def _collection_guard(self):
        try:
            from china_stock_sim.ledger.document_objects import file_identity
            path = self.market.repository.path
            wal = path.with_name(path.name + '-wal')
            position = self.market.statement_changes(None, knowledge_cutoff=self._now().isoformat())
            if position:
                return {'cursor': position['token'], 'validator': archive_finance.scheduling_identity(verification_identity()), 'db': file_identity(path),
                        'wal': file_identity(wal) if wal.exists() else None}
        except (AttributeError, OSError, ValueError, KeyError):
            pass
        return None

    def _review_frozen_tail(self, day, target, accounts):
        """Confirm existing plans only. Changes in settlement inputs need ordinary recovery."""
        configured = s4_options(self.settings)
        if (not configured or not self.settings.raw['execution']['enabled'] or
                not callable(getattr(self.ledger, 'frozen_plan_receipt', None))):
            return False
        account = configured[0]
        schedule = self._schedule() if self.due_reuse is not None else None
        if schedule and (schedule.get('completed_session') != day or schedule.get('planning_target') != target):
            return False
        for identity in [*accounts, account]:
            revision = self.ledger.revision_state(identity)
            start = revision.get('simulation_start_session')
            if not start or start > target or revision.get('restate_from'):
                return False
            if start <= day and (revision.get('settled_through') != day or revision.get('valued_through') != day):
                return False
        for identity in [account, *accounts]:
            if self.ledger.revision_state(identity)['simulation_start_session'] <= day:
                review = (self._refresh_inputs(identity, day, reuse_schedule=schedule) if schedule
                          else self._refresh_inputs(identity, day))
                if review.get('state') not in {'APPLIED', 'ALREADY_APPLIED'} or review.get('changed') is not False:
                    return False
        complete = True
        for identity in [*accounts, account]:
            if self._remaining() <= 0:
                return False
            def confirm(identity=identity):
                receipt = self.ledger.frozen_plan_receipt(identity, target_session=target)
                if receipt['state'] == 'UNAVAILABLE' and self._remaining() > 0:
                    receipt = refresh_frozen_receipt(self, identity, target, receipt)
                if receipt['state'] == 'READY' and receipt.get('plan_id'):
                    return {'state': 'FROZEN', 'plan_id': receipt['plan_id'], 'reason': 'FROZEN_PLAN_EXISTS'}
                return {'state': 'WAITING', 'reason': 'FROZEN_PROOF_PENDING'}
            observed = self._observe('plan', confirm, session=day, target_session=target, account_id=identity)
            if observed['state'] != 'FROZEN':
                complete = False
        return complete

    def _archive_inputs_current(self, proof, day, target, accounts):
        try:
            current = self._collection_guard()
            if not current or any(current[k] != proof[k] for k in ('db', 'wal', 'validator')):
                return False
            now = self._now()
            sampled = aware_time(proof['cursor']['cutoff'])
            # Periodically allow normal provider revalidation even without local writes.
            if not timedelta(0) <= now - sampled < timedelta(minutes=30):
                return False
            changes = self.market.statement_changes(proof['cursor'], knowledge_cutoff=now.isoformat())
            schedule = self._schedule()
            if (not changes or changes['changes'] != [] or schedule.get('completed_session') != day
                    or schedule.get('planning_target') != target or not self.settings.report.is_file()):
                return False
            month = schedule.get('last_completed_month_end')
            if month and (self.journal.get_task('month-end:' + month) or {}).get('state') != 'COMPLETE':
                return False
            configured = s4_options(self.settings)[0]
            cache = (self.scheduled and self.run_id and isinstance(self.ledger, LedgerService)
                     and isinstance(self.due_reuse, WorkflowDueReuse))
            task = 'archive-finance:' + day + ':' + target
            saved = (self.journal.get_task(task) or {}).get('result', {}) if cache else {}
            earned = {}
            report_pending = False
            all_plans_frozen = len(set(accounts) | {configured}) == 4
            # This certificate only schedules archive time. Execution, restore and
            # publication still verify all their original evidence at point of use.
            for account in [*accounts, configured]:
                rev = self.ledger.revision_state(account)
                report_pending |= bool(rev['report_pending'])
                if (rev['restate_from'] or rev['settled_through'] != day
                        or rev['valued_through'] != day):
                    return False
                if cache:
                    key = archive_finance.certificate(self, account, day, target, rev, current, now)
                    if archive_finance.fresh(self, saved.get(account), key, now, account, target):
                        earned[account] = saved[account]
                        all_plans_frozen &= saved[account]['state'] == 'FROZEN'
                        continue
                receipt = self.ledger.frozen_plan_receipt(account, target_session=target)
                plan_id = receipt.get('plan_id')
                terminal = True
                if receipt['state'] == 'UNAVAILABLE':
                    header = self.ledger.get_plan_header(account, target_session=target)
                    if not header:
                        return False
                    # Older frozen plans may require the authoritative original.
                    self.execution._view(account, header['plan_id'])
                    plan_id = header['plan_id']
                elif receipt['state'] != 'READY':
                    if account != configured or receipt['state'] != 'ABSENT':
                        return False
                    missed = self.ledger.no_plan_status(account, target) or {}
                    terminal = (missed.get('reason') == 'MISSED_CUTOFF' and
                                now >= aware_time(target + 'T09:00:00+08:00'))
                    if not terminal:
                        waiting = current_wait(self, account, day, target)
                        if not waiting:
                            return False
                        retry = waiting.get('next_retry_at')
                        if retry:
                            self.s4_backup_retry_at = aware_time(retry)
                            if self.s4_backup_retry_at <= self._now():
                                return False
                all_plans_frozen &= bool(plan_id)
                if not self.due_reuse.confirmed_empty(account, schedule) and self._due(account, schedule):
                    return False
                if cache:
                    if self.ledger.revision_state(account) != rev:
                        return False
                    if terminal and (plan_id or receipt['state'] == 'ABSENT'):
                        earned[account] = {'key': key, 'confirmed_at': now.isoformat(), 'cursor': current['cursor'],
                                           'state': 'FROZEN' if plan_id else 'MISSED_CUTOFF', 'plan_id': plan_id}
            # A report acknowledgement is a delivery step. Keep it on the report path
            # when this exact completed collection still covers all four frozen plans.
            if report_pending and not all_plans_frozen:
                return False
            final = self._collection_guard()
            end = self._now()
            if (final is None or any(current[k] != final[k] for k in ('db', 'wal', 'validator'))
                    or not timedelta(0) <= end - sampled < timedelta(minutes=30)
                    or archive_finance.boundary(now, self.settings.raw['schedule']) !=
                       archive_finance.boundary(end, self.settings.raw['schedule'])
                    or self.market.statement_changes(proof['cursor'], knowledge_cutoff=end.isoformat())['changes'] != []):
                return False
            if cache and earned != saved:
                self.journal.save_task(task, now=end, state='COMPLETE', result=earned)
            return True
        except (AttributeError, OSError, ValueError, RuntimeError, KeyError, TypeError):
            return False

    def _settle_day(self, account, day):
        if self.due_reuse is not None:
            self.due_reuse.invalidate(account)
        def phase(name, function):
            if self._remaining() <= 0:
                return {'state': 'WAITING', 'reason': 'RUN_BUDGET_EXHAUSTED', 'budget_exhausted': True}
            return self._observe(name, function, session=day, account_id=account)
        before = phase('entitlements_before', lambda: self.days.before_execution(account, day))
        if before.get('budget_exhausted'):
            return before
        before_outcome = stage_outcome('entitlements_before', before)
        if before_outcome.get('state') == 'BUSY':
            return before_outcome
        def execute():
            plan = self.ledger.get_plan_header(account, target_session=day)
            return (self.execution.settle(account, plan['plan_id'],
                operation_id='workflow-execution:' + policy_digest({'account': account, 'day': day}),
                knowledge_cutoff=self._now().isoformat(),
                should_continue=lambda: self._remaining() > 0) if plan else
                self.days.missing_plan(account, day))
        execution = phase('execution', execute)
        if execution.get('budget_exhausted') or execution.get('state') == 'BUSY':
            return execution
        unresolved = [o for o in self.ledger.workflow_status(account, through=day)['orders']
                      if o['target_session'] <= day]
        after = phase('entitlements_after', lambda: self.days.after_execution(
            account, day, orders_complete=not unresolved))
        if after.get('budget_exhausted'):
            return after
        after_outcome = stage_outcome('entitlements_after', after)
        if after_outcome.get('state') == 'BUSY':
            return after_outcome
        closed = phase('close', lambda: self.days.close(account, day))
        if closed.get('budget_exhausted'):
            return closed
        if (closed.get('receipt') or {}).get('state') == 'BUSY':
            return closed['receipt']
        statement = closed.get('statement')
        close_outcome = stage_outcome('close', closed)
        execution_outcome = stage_outcome('execution', execution)
        blocks = {row.get('state') for row in (before_outcome, execution_outcome, after_outcome, close_outcome)}
        state = next((code for code in ('INTEGRITY_ERROR', 'FAILED', 'ERROR', 'INVALID_INPUT',
                                        'CONFLICT', 'STALE_ACCOUNT') if code in blocks), None)
        if state is None:
            completed = {'APPLIED', 'ALREADY_APPLIED', 'COMPLETE', 'SKIPPED', 'NOT_APPLICABLE'}
            state = 'COMPLETE' if blocks <= completed else 'WAITING_DATA'
        issues = sorted({row['kind'] for row in (statement or {}).get('issues', [])
                         if isinstance(row.get('kind'), str)})
        return {'state': state, 'account_id': account,
                'session': day, 'accounting_status': (statement or {}).get('accounting_status'),
                'valuation_status': (statement or {}).get('valuation_status'),
                'reasons': [{'kind': kind} for kind in issues],
                'before': before, 'execution': execution, 'after': after, 'close': closed}

    @observed('input_review')
    def _refresh_inputs(self, account, day, *, reuse_schedule=None):
        # Both endpoints of the market cursor, original dependencies, account and
        # calendar are checked inside this observed phase before a proof is reused.
        if reuse_schedule and self.due_reuse.confirmed_empty(account, reuse_schedule):
            return {'state': 'ALREADY_APPLIED', 'changed': False, 'reason': 'VERIFIED_NO_STATEMENT_INPUT_CHANGE'}
        if self.due_reuse is not None:
            self.due_reuse.invalidate(account)
        return self._step('statement-inputs:' + day + ':' + account,
            lambda: self.days.write('refresh_statement_inputs', account, {
                'session': day, 'knowledge_cutoff': self._now().isoformat()},
                tag=self.ledger.revision_state(account)['account_revision']))

    def _report_planning(self):
        if not self.scheduled or not self.report_target:
            return None
        optional = s4_options(self.settings)
        if optional:
            account = optional[0]
            if any(row['account_id'] == account for row in self._accounts()):
                active = self.ledger.revision_state(account).get('simulation_start_session')
                if active and active<=self.report_target:
                    return planning_status(self, self.report_target)
        return {'target':self.report_target}

    def _published_planning(self):
        try:
            return json.loads((self.settings.report.parent / '.publication.json').read_bytes()).get('planning')
        except (ValueError, OSError):
            return None

    def _publish(self):
        planning = self._report_planning()
        limit = self.deadline
        if self.scheduled:
            seconds = FROZEN_TAIL_SLICE_SECONDS if getattr(self, 'frozen_archive_tail', False) else MANUAL_BACKUP_SLICE_SECONDS
            now = self._now()
            for horizon in (self.planning_deadline, getattr(self, 's4_backup_retry_at', None), getattr(self, 's4_cutoff', None)):
                if horizon and horizon > now:
                    seconds = min(seconds, (horizon - now).total_seconds())
            if getattr(self, 'frozen_archive_tail', False):
                seconds = min(seconds, self._backup_budget())
            limit = min(limit - self._s4_work_reserve(), monotonic() + seconds)
        options = ({'deadline': limit, 'planning': planning, 'planning_guard': self._report_planning}
                   if self.renderer is write_ledger_report else {})
        outcome = (stage('report.verify_release', lambda: recover_ledger_report(self.settings, self.ledger, planning=planning),
                         run_id=self.run_id) if self.renderer is write_ledger_report else None)
        if outcome is None:
            snapshot = stage('report.snapshot', lambda: read_snapshot(self.settings),
                             run_id=self.run_id)
            outcome = stage('report.render', lambda: self.renderer(
                self.settings, snapshot, ledger=self.ledger, **options), run_id=self.run_id)
        acknowledgments = []
        for item in outcome['published']:
            pending = self.ledger.revision_state(item['account_id'])
            if not pending['report_pending']:
                continue
            if self.due_reuse is not None:
                self.due_reuse.invalidate(item['account_id'])
            receipt = stage('report.confirm', lambda: self.ledger.record_step_result(item['account_id'], {
                'effective_date': self._now().date().isoformat(), 'step': 'report',
                'status': 'SUCCEEDED', 'rendered_revision': item['report_revision']},
                operation_id=f'published:{item["report_revision"]}',
                expected_revision=item['account_revision']), run_id=self.run_id,
                account_id=item['account_id'])
            acknowledgments.append(receipt)
        return {'state': 'COMPLETE' if all(r['state'] in SUCCESS for r in acknowledgments)
                else 'WAITING', 'published': outcome['published']}

    @observed('report_daily')
    def _report(self, *, phase='report_daily'):
        if self._remaining() <= 0:
            return self._step('report', self._publish)
        pending = False
        for account in self._accounts():
            try:
                pending |= self.ledger.revision_state(account['account_id'])['report_pending']
            except Exception:
                pending = True
        changed = (self.scheduled and getattr(self, 'renderer', None) is write_ledger_report
                   and self._report_planning() != self._published_planning())
        if pending or changed or not self.settings.report.is_file():
            return self._step('report', self._publish, cooldown=not changed)
        return {'state': 'SKIPPED', 'reason': 'CURRENT_REPORT_ALREADY_PUBLISHED'}

    def _plan(self, account, schedule):
        if schedule['state'] != 'READY':
            return {'state': 'WAITING_CALENDAR', 'reason': 'PLANNING_CALENDAR_NOT_READY'}
        target = schedule.get('planning_target')
        if not target:
            return {'state': 'SKIPPED', 'reason': 'NO_KNOWN_NEXT_SESSION'}
        revision = self.ledger.revision_state(account)
        if revision.get('pending_freeze'):
            confirmation = self.ledger.recover_freeze_confirmation(account, target)
            if confirmation['state'] not in {'APPLIED', 'ALREADY_APPLIED', 'SKIPPED'}:
                return confirmation
        start = revision['simulation_start_session']
        if not start or target < start:
            return {'state': 'SKIPPED', 'reason': 'ACCOUNT_NOT_ACTIVATED'}
        if not schedule.get('plan_allowed'):
            if self.ledger.get_plan_header(account, target_session=target):
                return self.strategy.recover(account, target, summary=True)
            existing = self.ledger.get_strategy_decision(account, target_session=target)
            if existing and existing['state'] not in {'FROZEN', 'MISSED_CUTOFF', 'CONFIG_CHANGED',
                    'STALE_INPUT', 'MODEL_FAILED', 'INVALID'}:
                return self.strategy.recover(account, target, summary=True)
            return self.days.missing_plan(account, target, 'MISSED_CUTOFF')
        policy = self.ledger.get_account_policy(account, target)['policy']
        key = STRATEGY_KEYS.get(policy['strategy_id'])
        if not key or not self.settings.raw['strategies'][key]['enabled']:
            return {'state': 'SKIPPED', 'reason': 'STRATEGY_DISABLED'}
        return self.strategy.recover(account, target, summary=True)

    def _settle_before_discovery(self, schedule, accounts, download):
        """Give already frozen orders and overdue statements their own data scope."""
        day, target = schedule['completed_session'], schedule['planning_target']
        if not self.settings.raw['execution']['enabled'] or not accounts:
            return
        due = {account: self._due(account, schedule) for account in accounts}
        earliest = min((dates[0] for dates in due.values() if dates), default=None)
        if not earliest:
            return
        ready = [a for a, dates in due.items() if dates and dates[0] == earliest]
        if self.settings.raw['market']['enabled']:
            self._collect(earliest, ready, target, download, historical=True, suffix=':settlement')
        for account in ready:
            if self._remaining() < 5:
                break
            refreshed = self._refresh_inputs(account, day)
            if refreshed['state'] not in SUCCESS:
                continue
            current = self._due(account, schedule)
            if current and current[0] == earliest:
                self._observe('settlement', lambda a=account: self._step(
                    f'settle:{earliest}:{a}', lambda: self._settle_day(a, earliest),
                    fingerprint=lambda: self._failure_fingerprint(a, earliest, 'settle')),
                    session=earliest, account_id=account)

    def _plan_step(self, account, schedule):
        target = schedule.get('planning_target')
        key = 'plan:' + str(target) + ':' + account
        if self.scheduled and target and callable(getattr(self.ledger, 'frozen_plan_receipt', None)):
            prior = self.journal.get_task(key) or {}
            previous_id = (prior.get('result') or {}).get('plan_id')
            if prior.get('state') == 'COMPLETE' and previous_id:
                receipt = self.ledger.frozen_plan_receipt(account, target_session=target)
                if receipt.get('state') == 'READY' and receipt.get('plan_id') == previous_id:
                    return {'state': 'FROZEN', 'plan_id': previous_id, 'reason': 'FROZEN_PLAN_EXISTS'}
        # A generic timer does not establish that this household's waiting inputs,
        # account revision and cutoff are unchanged. Its policy enforces provider limits.
        return self._step(key, lambda: self._plan(account, schedule), cooldown=False)

    def _planning_window(self, schedule, accounts):
        target = schedule.get('planning_target')
        if not target or not schedule.get('plan_allowed'):
            return None
        try:
            missing = False
            strategies = self.settings.raw['strategies']
            for account in accounts:
                if self.ledger.get_plan_header(account, target_session=target):
                    continue
                start = self.ledger.revision_state(account)['simulation_start_session']
                if not start or target < start:
                    continue
                policy = self.ledger.get_account_policy(account, target)['policy']
                key = STRATEGY_KEYS.get(policy['strategy_id'])
                if key and strategies[key]['enabled']:
                    missing = True
                    break
        except (OSError, ValueError, TypeError, KeyError):
            missing = True
        if not missing:
            return None
        cutoff = aware_time(target + 'T09:00:00+08:00')
        return (cutoff - self._now()).total_seconds()

    def _closed_model_target(self, step, target):
        account = step['step'].rsplit(':', 1)[-1]
        if (not target or step.get('state') != 'MODEL_FAILED'
                or step['step'] != f'plan:{target}:{account}'):
            return False
        # A superseded or unreadable receipt leaves financial work eligible.
        lookup = getattr(self.ledger, 'no_plan_status', None)
        try:
            absent = lookup(account, target) if callable(lookup) else None
        except (OSError, ValueError):
            return False
        return bool(absent and absent.get('kind') == 'NO_PLAN' and absent.get('target_session') == target
                    and absent.get('status') == 'MODEL_FAILED')

    def _finance_can_advance(self, schedule, accounts):
        if not schedule.get('plan_allowed') or self._planning_window(schedule, accounts) is None:
            return False
        target = schedule['planning_target']
        waiting = set()
        for step in self.steps:
            if not self._external_account_wait(step):
                continue
            account = step['step'].rsplit(':', 1)[-1]
            if step['state'] == 'MODEL_FAILED':
                if self._closed_model_target(step, target):
                    waiting.add(account)
            elif step.get('next_retry_at') or step.get('reasons') or step.get('reason'):
                waiting.add(account)
        return any(a not in waiting and not self.ledger.get_plan_header(a, target_session=target)
                   for a in accounts)

    def _report_waits_for_plans(self, schedule, accounts):
        return self._finance_can_advance(schedule, accounts)

    def _versions(self):
        versions = []
        for account in self._accounts():
            row = self.ledger.revision_state(account['account_id'])
            versions.append([row['account_id'], row['account_revision'], row['report_revision']])
        return sorted(versions)

    @staticmethod
    def _external_account_wait(step):
        return (step.get('step', '').startswith(('data:', 'month-end:', 'plan:', 'settle:', 'statement-inputs:'))
                and step.get('state') in {'PARTIAL', 'WAITING', 'WAITING_DATA', 'WAITING_INPUT',
                                          'MODEL_FAILED', 'BUDGET_PAUSED'}
                and not step.get('budget_exhausted'))

    def _combined_evening(self, day, schedule, download):
        """The workspace writer lock spans A, the optional stage and B."""
        configured = s4_options(self.settings)
        target = schedule.get('planning_target')
        if (not configured or not target or self._remaining() < 5
                or not callable(getattr(self.ledger, 'check_workflow_capture', None))):
            return None
        account = configured[0]
        if account not in {row['account_id'] for row in self._accounts()}:
            return None
        revision = self.ledger.revision_state(account)
        if not revision.get('simulation_start_session') or revision['simulation_start_session']>target:
            return None
        existing = self.ledger.frozen_plan_receipt(account, target_session=target)
        if existing['state'] == 'UNAVAILABLE':
            existing = refresh_frozen_receipt(self, account, target, existing)
        if existing['state'] not in {'READY','ABSENT'}:
            return {'state':'WAITING','reason':'FROZEN_PROOF_PENDING','account_id':account}
        # Settlement is independently due after 09:00 as well as before it.
        # A peer failure or an already-frozen N plan cannot discharge S4's D duties.
        waiting = current_wait(self, account, day, target) if existing['state']=='ABSENT' else None
        can_plan = bool(schedule.get('plan_allowed') and
                        (aware_time(target+'T09:00:00+08:00')-self._now()).total_seconds()>=5)
        own_due = False
        if revision['simulation_start_session']<=day and (existing['state']=='READY' or waiting or not can_plan):
            own_due = bool(revision.get('restate_from') or self._due(account,schedule))
        if existing["state"] == "READY":
            self.s4_cutoff = None
        if not own_due and (existing['state']=='READY' or not can_plan):
            return None
        if waiting and not own_due:
            return waiting
        versions = self._versions()
        key = 'backup:' + day + ':' + policy_digest(versions)
        previous = self.journal.get_task(key) or {}
        backup_id = 'daily-workflow-' + policy_digest({'task': key, 'replaces': None})
        if previous.get('state') == 'COMPLETE':
            backup_id = previous['result']['backup_id']
            # A sealed point still retains the immutable capture. Verify its captured
            # ledger/config identity without auditing every evidence object before S4.
            self._expect_capture(day, target, backup_id, versions)
            protected = self.ledger.check_workflow_capture(backup_id, versions, allow_sealed=True)
        else:
            self._expect_capture(day, target, backup_id, versions)
            capture = self._observe('backup', lambda: self.ledger.capture_workflow_backup(backup_id, versions),
                                    session=day)
            protected = capture['state'] == 'READY' and self.ledger.check_workflow_capture(backup_id, versions, allow_sealed=True)
        if not protected or self._versions() != versions or self._remaining() < 5:
            reason = ("S4_CAPTURE_UNVERIFIED" if not protected else
                      "S4_CAPTURE_REVISION_CHANGED" if self._versions() != versions else "S4_ROUND_BUDGET_EXHAUSTED")
            self.steps.append({"step": "s4-protection", "state": "WAITING", "reason": reason})
            return None
        # Delivery is separately tracked. A failed report must never bless a failed capture.
        try:
            if self.renderer is write_ledger_report:
                self._pin_report(backup_id, versions, day)
            elif recover_ledger_report(self.settings, self.ledger) is None:
                self.steps.append({"step": "pre-s4-report", "state": "WAITING", "reason": "REPORT_PENDING"})
        except (OSError, ValueError, RuntimeError, KeyError, sqlite3.Error) as exc:
            self.steps.append({"step": "pre-s4-report", **safe_error(exc)})
        if self._versions() != versions or self._remaining() < 5:
            self.steps.append({"step": "s4-protection", "state": "WAITING", "reason": "S4_CAPTURE_RECHECK_REQUIRED"})
            return None
        current = self._schedule()
        if (current.get('completed_session') != day or current.get('planning_target') != target
                or not own_due and not current.get('plan_allowed')):
            return None
        self.evening_finance_pending = True
        primary = {'state': 'COMPLETE', 'session': day, 'target_session': target}
        try:
            outcome = optional_round(self, primary, download)
            if outcome and outcome.get("state") == "FROZEN":
                self.s4_cutoff = None
        except Exception:
            outcome = {'state': 'FAILED', 'reason': 'S4_OBSERVATION_FAILED'}
        try:
            if self._versions() != versions:
                if self.due_reuse is not None:
                    self.due_reuse.invalidate(configured[0])
                changed = self._versions()
                new_key = 'backup:' + day + ':' + policy_digest(changed)
                new_id = 'daily-workflow-' + policy_digest({'task': new_key, 'replaces': None})
                self._expect_capture(day, target, new_id, changed)
                second = self._observe('backup', lambda: self.ledger.capture_workflow_backup(new_id, changed),
                                       session=day)
                if second['state'] != 'READY' or not self.ledger.check_workflow_capture(new_id, changed, allow_sealed=True):
                    self.steps.append({'step': new_key, 'state': 'WAITING', 'reason': 'BACKUP_CAPTURED_PENDING'})
                elif self.renderer is write_ledger_report:
                    self._pin_report(new_id, changed, day)
        except Exception as exc:
            self.steps.append({'step': 'post-s4-report-backup', **safe_error(exc)})
        return outcome

    def _expect_capture(self, day, target, backup_id, versions):
        if self.observing and hasattr(self.journal, 'expect_evening_capture'):
            self.journal.expect_evening_capture(day, target, backup_id, versions, self._now())

    def _defer_budget_capture(self, day, target):
        """Record only a missed normal capture, never start backup work after the deadline."""
        if not (self.scheduled and self.observing and target and self.renderer is write_ledger_report):
            return
        advanced = {unit[0] for unit in self.continuation_units}
        changed = any(
            step['step'] in advanced and (
                (step['step'].startswith('plan:' + target + ':') and step.get('state') == 'FROZEN'
                 and step.get('plan_id')) or
                (step['step'].startswith('settle:' + day + ':') and step.get('state') == 'COMPLETE'))
            for step in self.steps)
        if not changed:
            return
        scope = self._target_archive_scope({'session': day, 'target_session': target})
        if not scope:
            return
        versions = self._versions()
        if any(row.get('versions') == versions for row in scope.get('deliveries', {}).values()):
            return
        key = 'backup:' + day + ':' + policy_digest(versions)
        identity = 'daily-workflow-' + policy_digest({'task': key, 'replaces': None})
        task = f'budget-capture:{day}:{target}:{identity}'
        self.journal.save_task(task, now=self._now(), state='WAITING', run_id=self.run_id,
            result={'state': 'WAITING', 'reason': 'RUN_BUDGET_EXHAUSTED', 'run_id': self.run_id,
                    'session': day, 'target_session': target, 'versions': versions, 'backup_id': identity})

    def _resume_budget_capture(self, schedule):
        """Under the normal workspace writer, pin a still-current revision before new writes."""
        day, target = schedule['completed_session'], schedule.get('planning_target')
        if (not target or not schedule.get('plan_allowed') or self._remaining() <= PLAN_TIME_RESERVE_SECONDS
                or (aware_time(target + 'T09:00:00+08:00') - self._now()).total_seconds() <= PLAN_TIME_RESERVE_SECONDS):
            return
        try:
            current = self.journal.read_current()
        except Exception as exc:
            self.steps.append({'step': 'budget-capture', **safe_error(exc)})
            return
        for key, task in current['tasks'].items():
            if not key.startswith('budget-capture:') or task['state'] not in {'WAITING', 'FAILED'}:
                continue
            try:
                saved = task['result']
                try:
                    result = self._observe('backup', lambda: self._protect_budget_capture(key, saved, day, target),
                                           session=day, target_session=target)
                except Exception as exc:
                    result = safe_error(exc)
                self.journal.save_task(key, now=self._now(), state=result['state'], run_id=self.run_id,
                    result={**saved, **result, 'resumed_by': self.run_id})
            except Exception as exc:
                result = safe_error(exc)
            if result['state'] not in SUCCESS:
                self.steps.append({'step': key, **result})

    def _protect_budget_capture(self, task, saved, day, target):
        if (day, target) != (saved['session'], saved['target_session']):
            return {'state': 'SKIPPED', 'reason': 'HANDOFF_TARGET_CHANGED'}
        if not s4_options(self.settings) or self.renderer is not write_ledger_report:
            return {'state': 'SKIPPED', 'reason': 'HANDOFF_WINDOW_CLOSED'}
        cutoff = aware_time(target + 'T09:00:00+08:00')

        def affordable():
            return min(self._remaining(), (cutoff - self._now()).total_seconds()) > PLAN_TIME_RESERVE_SECONDS

        versions, identity = saved['versions'], saved['backup_id']
        key = 'backup:' + day + ':' + policy_digest(versions)
        if (task != f'budget-capture:{day}:{target}:{identity}' or not saved.get('run_id')
                or identity != 'daily-workflow-' + policy_digest({'task': key, 'replaces': None})):
            return {'state': 'FAILED', 'reason': 'HANDOFF_IDENTITY_MISMATCH'}
        if self._versions() != versions:
            return {'state': 'SKIPPED', 'reason': 'BACKUP_REVISIONS_CHANGED'}
        scope = self._target_archive_scope(saved)
        if not scope:
            return {'state': 'FAILED', 'reason': 'HANDOFF_TARGET_UNAVAILABLE'}
        if any(row.get('versions') == versions for row in scope.get('deliveries', {}).values()):
            return {'state': 'COMPLETE', 'reason': 'HANDOFF_ALREADY_CAPTURED'}
        # A crash can leave a valid ledger capture without pinned report inputs.
        pending = {r['backup_id'] for r in self.ledger.pending_workflow_backups()}
        if not affordable():
            return {'state': 'WAITING', 'reason': 'PLANNING_WINDOW_RESERVED'}
        self._expect_capture(day, target, identity, versions)
        if identity not in pending:
            if not affordable():
                return {'state': 'WAITING', 'reason': 'PLANNING_WINDOW_RESERVED'}
            capture = stage('backup.capture', lambda: self.ledger.capture_workflow_backup(identity, versions),
                            run_id=self.run_id, session=day, backup_id=identity)
            if capture.get('state') != 'READY':
                return {'state': 'FAILED', 'reason': capture.get('reason') or 'CAPTURED_BACKUP_UNAVAILABLE'}
        if not affordable():
            return {'state': 'WAITING', 'reason': 'PLANNING_WINDOW_RESERVED'}
        if not self.ledger.check_workflow_capture(identity, versions, allow_sealed=True):
            return {'state': 'FAILED', 'reason': 'CAPTURED_BACKUP_UNAVAILABLE'}
        if self._versions() != versions:
            return {'state': 'FAILED', 'reason': 'BACKUP_REVISIONS_CHANGED'}
        if not affordable():
            return {'state': 'WAITING', 'reason': 'PLANNING_WINDOW_RESERVED'}
        self._pin_report(identity, versions, day)
        return {'state': 'COMPLETE', 'reason': 'HANDOFF_CAPTURE_PROTECTED'}

    def _pin_report(self, backup_id, versions, day):
        published = [{'account_id': a, 'account_revision': ar, 'report_revision': rr} for a, ar, rr in versions]
        def pin():
            if hasattr(self.market, 'repository'):
                return delivery.pin_source(self.settings, self.ledger, backup_id, published,
                                           self._now().isoformat(), self._report_planning())
            # Injected in-memory market adapters have no immutable on-disk snapshot.
            if not delivery.directory(self.settings, backup_id).exists():
                write_ledger_report(self.settings, read_snapshot(self.settings), ledger=self.ledger,
                                    deadline=self.deadline, capture_id=backup_id, planning=self._report_planning())
            return delivery.check_inputs(self.settings, backup_id, published, verify_assets=True)
        checked = self._observe('report_plan', pin, session=day)
        self.journal.evening_delivery(day, self.observation_context.get('target_session'), backup_id,
                                      self._now(), versions=versions)
        return checked

    @observed('backup')
    def _backup(self, day):
        if self._remaining() <= 0:
            return self._step('backup:' + day, lambda: None)
        versions = []
        for account in self._accounts():
            snapshot = stage('backup.snapshot', lambda: self.ledger.revision_state(
                account['account_id']), run_id=self.run_id,
                account_id=account['account_id'], session=day)
            versions.append([account['account_id'], snapshot['account_revision'],
                             snapshot['report_revision']])
        versions.sort()
        key = 'backup:' + day + ':' + policy_digest(versions)
        previous = self.journal.get_task(key)
        prior_verification = None
        if previous and previous['state'] == 'COMPLETE':
            if self._remaining() <= 0:
                return self._step(key, lambda: None)
            backup_id = previous['result'].get('backup_id')
            self.current_backup_id = backup_id
            pending = []
            if self.scheduled and callable(getattr(self.ledger, 'pending_workflow_backups', None)):
                pending = self.ledger.pending_workflow_backups()
                turn = (self.journal.get_task('archive-turn') or {}).get('result', {})
                if pending and turn.get('verify_id') == backup_id and turn.get('was_current'):
                    history = self._finish_pending_backup(pending, day)
                    if (history.get('state') in SUCCESS or
                            (history.get('verification_progress') or {}).get('units_this_call', 0)):
                        # The current seal still needs verification even if the last older
                        # capture just finished. Keep its creation receipt untouched.
                        waiting = {'state': 'WAITING', 'reason': 'BACKUP_VERIFICATION_NOT_COMPLETE',
                                   'backup_id': backup_id, 'advanced': True}
                        self.steps.append({'step': 'backup-verify:' + backup_id, **waiting})
                        return waiting
            prior_verification = stage('backup.verify', lambda: self._verify_backup(backup_id),
                run_id=self.run_id, session=day, backup_id=backup_id)
            record_backup_delivery_progress(prior_verification, run_id=self.run_id, backup_id=backup_id)
            if prior_verification['state'] == 'READY':
                if pending:
                    return self._finish_pending_backup(pending, day)
                return {'state': 'SKIPPED', 'reason': 'COMPLETE_BACKUP_ALREADY_EXISTS'}
            if prior_verification['state'] not in {'PARTIAL', 'INTEGRITY_ERROR'}:
                # Incomplete checking is not evidence of a broken recovery point.
                # Keep the original COMPLETE creation task and its backup_id;
                # the verifier owns its separate, bounded continuation record.
                waiting = {**prior_verification, 'state': 'WAITING', 'backup_id': backup_id,
                    'reason': prior_verification.get('reason') or 'BACKUP_VERIFICATION_NOT_COMPLETE'}
                summary = compact(waiting)
                verification_key = 'backup-verify:' + str(backup_id)
                progress = prior_verification.get('verification_progress') or {}
                if pending and self._remaining() > 0:
                    self.journal.save_task('archive-turn', now=self._now(), state='COMPLETE',
                        result={'backup_id': backup_id, 'verify_id': backup_id, 'was_current': True})
                    if not progress.get('units_this_call') and self._backup_budget() > 0:
                        self._finish_pending_backup(pending, day)
                if self.scheduled and progress.get('units_this_call', 0):
                    if (prior_verification.get('state') == 'WAITING' and prior_verification.get('budget_exhausted') is True
                            and prior_verification.get('reason') == 'BACKUP_VERIFICATION_BUDGET_EXHAUSTED'
                            and prior_verification.get('backup_id') == backup_id and progress.get('operation') == 'independent_verify'
                            and getattr(self, 'archive_slice_deadline', None) is not None):
                        self._primary_archive_pause = (self.run_id, backup_id, self.archive_slice_deadline,
                                                      progress, self._sealed_manifest_stamp(backup_id))
                    self.continuation_units.append([verification_key, progress.get('units_completed'),
                                                    prior_verification.get('verification_phase')])
                self.journal.step(self.run_id, verification_key, now=self._now(),
                                  state='WAITING', result=summary)
                self.steps.append({'step': verification_key, **summary})
                return waiting
        def backup():
            if self.scheduled and callable(getattr(self.ledger, 'capture_workflow_backup', None)):
                replaced = previous['result'].get('backup_id') if prior_verification else None
                identity = policy_digest({'task': key, 'replaces': replaced})
                result = self._backup_current_capture(identity, versions, day)
                if result.get('reason') == 'CAPTURED_BACKUP_UNAVAILABLE':
                    result = self._backup_current_capture(policy_digest({'replaces': identity}), versions, day)
            else:
                result = stage('backup.write', lambda: self.ledger.backup(label='daily'),
                               run_id=self.run_id, session=day)
            if prior_verification:
                result = {**result, 'reasons': [{'kind': 'PREVIOUS_BACKUP_UNAVAILABLE',
                    'state': prior_verification['state'],
                    'backup_id': previous['result'].get('backup_id')}]}
            return result
        if self.scheduled and previous and (previous.get('result') or {}).get('reason') == 'BACKUP_CAPTURED_PENDING':
            # Each capture has its own cooldown. A blocked old capture cannot cool the parent queue.
            return self._step(key, backup, cooldown=False)
        return self._step(key, backup)

    def _backup_current_capture(self, identity, versions, day):
        backup_id = 'daily-workflow-' + identity
        self.current_backup_id = backup_id
        previous = self.journal.get_task('backup-finish:' + backup_id) or {}
        if previous.get('result', {}).get('reason') == 'CAPTURED_BACKUP_UNAVAILABLE':
            return {'state': 'INTEGRITY_ERROR', 'backup_id': backup_id,
                    'reason': 'CAPTURED_BACKUP_UNAVAILABLE'}
        if self._remaining() <= 0:
            return {'state': 'WAITING', 'reason': 'RUN_BUDGET_EXHAUSTED', 'budget_exhausted': True}
        self._expect_capture(day, self.observation_context.get('target_session'), backup_id, versions)
        captured = stage('backup.capture', lambda: self.ledger.capture_workflow_backup(backup_id, versions),
                         run_id=self.run_id, session=day, backup_id=backup_id)
        if captured['state'] != 'READY':
            return captured
        pending = self.ledger.pending_workflow_backups()
        if any(row['backup_id'] == backup_id for row in pending):
            if self.renderer is write_ledger_report and self.observing:
                self._pin_report(backup_id, versions, day)
            finished = self._finish_pending_backup(pending, day)
            if finished.get('reason') == 'BACKUP_WINDOW_RESERVED':
                return {'state': 'WAITING', 'backup_id': backup_id, 'reason': 'BACKUP_WINDOW_RESERVED'}
            if finished.get('backup_id') == backup_id:
                return finished
            if finished.get('state') in SUCCESS and self._remaining() > 0:
                remaining = self.ledger.pending_workflow_backups()
                if len(remaining) == 1 and remaining[0]['backup_id'] == backup_id:
                    return self._finish_pending_backup(remaining, day)
            if (finished.get('state') in SUCCESS or finished.get('advanced') or
                    (finished.get('verification_progress') or {}).get('units_this_call', 0) > 0):
                # A different capture advanced. Keep the parent eligible at the next tick.
                return {'state': 'WAITING', 'backup_id': backup_id, 'reason': 'BACKUP_CAPTURED_PENDING',
                        'advanced': True}
            return {'state': 'WAITING', 'backup_id': backup_id, 'reason': 'BACKUP_CAPTURED_PENDING'}
        recovered = self._verify_backup(backup_id)
        record_backup_delivery_progress(recovered, run_id=self.run_id, backup_id=backup_id)
        if recovered['state'] == 'READY':
            return {'state': 'COMPLETE', 'backup_id': backup_id}
        if recovered['state'] not in {'PARTIAL', 'INTEGRITY_ERROR'}:
            return {**recovered, 'backup_id': backup_id, 'state': 'WAITING'}
        self._step('backup-finish:' + backup_id, lambda: {
            'state': 'INTEGRITY_ERROR', 'backup_id': backup_id, 'reason': 'CAPTURED_BACKUP_UNAVAILABLE'},
            cooldown=False)
        return {'state': 'INTEGRITY_ERROR', 'backup_id': backup_id, 'reason': 'CAPTURED_BACKUP_UNAVAILABLE'}

    def _finish_pending_backup(self, rows, day, *, rotate_target=False):
        now = self._now()
        candidates = []
        for row in rows:
            key = 'backup-finish:' + row['backup_id']
            previous = self.journal.get_task(key) or {}
            retry = previous.get('next_retry_at')
            if not retry or aware_time(retry) <= now:
                known_damage = (row.get('reason') == 'CAPTURED_BACKUP_UNAVAILABLE'
                                or previous.get('result', {}).get('reason') == 'CAPTURED_BACKUP_UNAVAILABLE')
                last_attempt = previous.get('recorded_at') if rotate_target else None
                order = aware_time(last_attempt).timestamp() if last_attempt else 0
                candidates.append((known_damage, row['created_at'], key, row, order))
        if not candidates:
            return {'state': 'WAITING', 'reason': 'BACKUP_CAPTURED_PENDING'}
        turn = (self.journal.get_task('archive-turn') or {}).get('result', {})
        prefer_current = not turn.get('was_current', False)
        candidates.sort(key=lambda item: (item[0], (item[3]['backup_id'] == self.current_backup_id)
                                          != prefer_current, item[4], item[1], item[2]))
        result = {'state': 'WAITING', 'reason': 'BACKUP_CAPTURED_PENDING'}
        for _, _, key, row, _ in candidates:
            if self._remaining() <= 0:
                break
            began = monotonic()
            result = self._step(key, lambda: self._finish_captured_backup(row, day))
            if result.get('reason') == 'BACKUP_WINDOW_RESERVED':
                return result
            progress = result.get('verification_progress') or {}
            if result.get('state') in SUCCESS or progress.get('units_this_call', 0) or result.get('advanced'):
                self.journal.save_task('archive-turn', now=self._now(), state='COMPLETE',
                                       result={'backup_id': row['backup_id'], 'was_current': row['backup_id'] == self.current_backup_id})
                if self.scheduled and self.observing and hasattr(self.journal, 'archive_progress'):
                    self.journal.archive_progress(row['backup_id'], self._now(),
                                                  {**result, 'active_ms': round((monotonic() - began) * 1000)})
                return result
        return result

    def _finish_captured_backup(self, pending, day):
        self._round_scopes.add(None)
        backup_id = pending['backup_id']
        if pending.get('reason') == 'CAPTURED_BACKUP_UNAVAILABLE':
            return {'state': 'INTEGRITY_ERROR', 'backup_id': backup_id,
                    'reason': 'CAPTURED_BACKUP_UNAVAILABLE'}
        if self.defer_backup or self._remaining() <= 0:
            overdue = self._now() - aware_time(pending['created_at']) >= timedelta(hours=1)
            return {'state': 'WAITING', 'backup_id': backup_id,
                    'reason': 'BACKUP_OVERDUE' if overdue else 'BACKUP_CAPTURED_PENDING'}
        deadline = self.deadline
        if self.scheduled:
            budget = self._backup_budget()
            deadline = min(deadline, monotonic() + budget)
            if deadline <= monotonic():
                # No archive unit was dispatched. Re-evaluate the financial
                # window on the next real invocation; do not cool this capture.
                return {'state': 'WAITING', 'backup_id': backup_id, 'reason': 'BACKUP_WINDOW_RESERVED'}
        if self.renderer is write_ledger_report and backup_id.startswith('daily-workflow-'):
            stage('report.archive_revision', lambda: delivery.finish(self.settings, backup_id, deadline=deadline),
                  run_id=self.run_id, session=day, backup_id=backup_id)
        if self.scheduled:
            deadline = min(deadline, monotonic() + self._backup_budget())
            if deadline <= monotonic():
                # No archive unit was dispatched. Re-evaluate the financial
                # window on the next real invocation; do not cool this capture.
                return {'state': 'WAITING', 'backup_id': backup_id, 'reason': 'BACKUP_WINDOW_RESERVED'}
        kwargs = ({'deadline': deadline} if callable(getattr(self.ledger, 'check_workflow_capture', None))
                  else {})
        market = getattr(self.ledger, 'market', None)
        if self.scheduled and isinstance(self.ledger, LedgerService):
            from china_stock_sim.reporting.proof_reuse import prepare_archive_bindings
            prepare_archive_bindings(self.root, backup_id, deadline)
        if self.scheduled and self.observing and hasattr(self.journal, 'expect_archive_verification'):
            self.journal.expect_archive_verification(backup_id, self._now())
        with (market.repository.validation_scope() if isinstance(market, MarketDataService) else nullcontext()), self._archive_first_unit_window():
            result = stage('backup.write', lambda: self.ledger.finish_workflow_backup(backup_id, **kwargs),
                           run_id=self.run_id, session=day, backup_id=backup_id)
        record_backup_delivery_progress(result, run_id=self.run_id, backup_id=backup_id)
        if result.get('state') == 'COMPLETE' and self.observing and hasattr(self.journal, 'evening_delivery'):
            self.journal.evening_delivery(day, self.observation_context.get('target_session'), backup_id,
                                          self._now(), sealed=True)
        return result

    def run(self, *, download=False, scheduled=False):
        config = self.settings.raw
        if scheduled and not config['schedule']['enabled']:
            return {'state': 'DISABLED', 'reason': 'SCHEDULE_DISABLED'}
        window = automatic_window(self._now(), config['schedule'])
        if scheduled and window['quiet']:
            # CLI runtime observations retain the skipped trigger; no business
            # journal, task/cooldown, account read, lock, or financial work occurs.
            return {'state': 'SKIPPED', 'reason': 'SCHEDULE_QUIET_WINDOW',
                    'next_retry_at': window['next_allowed_at'], 'changed': False}
        if not any([config['market']['enabled'], config['execution']['enabled'],
                    *(s['enabled'] for s in config['strategies'].values())]):
            return {'state': 'DISABLED', 'reason': 'ALL_WORKFLOW_COMPONENTS_DISABLED'}
        with writer_lock(self.settings):
            self.run_id, self.steps = uuid4().hex, []
            # Each locked round selects its own exchange calendar, including after a handoff.
            self.observation_context = {}
            self._round_scopes = set()
            self.scheduled = scheduled
            seconds = config['schedule'].get('max_run_seconds', 3600)
            self.round_handoff_at = None
            if scheduled:
                from china_stock_sim.scheduler.planning import evening_due_at
                began = self._now()
                due_at = evening_due_at(began.date().isoformat(), config['schedule'])
                if began < due_at:
                    self.round_handoff_at = due_at
                    seconds = min(seconds, (due_at - began).total_seconds())
            if scheduled and config['schedule'].get('quiet_start'):
                now = self._now()
                quiet = datetime.combine(now.date(), datetime.strptime(
                    config['schedule']['quiet_start'], '%H:%M').time(), now.tzinfo)
                if quiet > now:
                    seconds = min(seconds, (quiet - now).total_seconds())
            self.deadline = min(monotonic() + seconds, getattr(self, 'invocation_deadline', float('inf')))
            self.journal.start(self.run_id, now=self._now(),
                               metadata={'download': download, 'scheduled': scheduled,
                                         'invocation': invocation_location(),
                                         'process_birth': probe_process(os.getpid()).get('birth')})
            self.observing = True
            self.due_reuse = WorkflowDueReuse(self) if scheduled else None
            result = None
            failed_scope = None
            try:
                review_scope = getattr(self.ledger, 'statement_input_review_scope', None)
                with (measure_run() as timing, ledger_write_budget(self.deadline),
                      verification_scope(self.root, persist=True) as verification_metrics,
                      review_scope() if callable(review_scope) else nullcontext()):
                    result = self._run(download)
                    if scheduled:
                        result = self._verify_sealed_deliveries(result)
                        result = self._weekly_drill(result)
                result = {**result, 'validation_metrics': dict(verification_metrics)}
            except Exception as exc:
                result = safe_error(exc)
                if result['state'] == 'FAILED' and len(self._round_scopes) == 1 and None not in self._round_scopes:
                    failed_scope = next(iter(self._round_scopes))
            finally:
                if result is not None and self.due_reuse is not None:
                    result = {**result, 'empty_due_reuse_hits': self.due_reuse.hits}
                self.due_reuse = None
            state = 'COMPLETE' if result['state'] in SUCCESS else 'PARTIAL'
            summary = compact(result)
            if self.scheduled:
                summary['timing_ms'] = {key: round(value * 1000) for key, value in timing.items()}
            if scheduled:
                failures = [row for row in self.steps if row.get('state') in {'FAILED','ERROR','INTEGRITY_ERROR','INVALID_INPUT'}]
                unready = [row for row in self.steps if row.get('state') not in SUCCESS]
                outcome = ('FAILED_STEP' if failures else 'COMPLETE' if result.get('state') in SUCCESS
                           else 'WAITING')
                pending_count = len(unready) if unready else (0 if outcome=='COMPLETE' else result.get('pending_archive_count'))
                if result.get('reason') or result.get('reasons'):
                    for reason in [result.get('reason'), *(r.get('kind') for r in result.get('reasons',[]) if isinstance(r,dict))]:
                        if reason and 'MISSED_CUTOFF' in str(reason):
                            outcome='MISSED_CUTOFF'
                            break
                summary.update(run_outcome=outcome,pending_count=pending_count)
                result.update(run_outcome=outcome,pending_count=pending_count)
                if unready:
                    blockers=[{'step':r.get('step'),'state':r.get('state'),'reason':r.get('reason'),
                               'next_retry_at':r.get('next_retry_at')} for r in unready[:8]]
                    summary['pending_steps']=blockers
                handoff = self.journal.get_task('workflow-continuation') or {}
                prior = handoff.get('result') or {}
                work = bool(not result.get('target_close_required') and self.continuation_units and (result.get('state') == 'PARTIAL'
                            or any(s.get('state') == 'COMPLETE' and s['step'].startswith('backup-finish:')
                                   for s in self.steps) and self.ledger.pending_workflow_backups()))
                token = policy_digest(self.continuation_units) if work else None
                if work and prior.get('token') != token:
                    result['continue_work'] = True
                    result['continuation_token'] = token
                    if outcome=='WAITING':
                        summary['run_outcome']=result['run_outcome']='SAFE_HANDOFF'
                if work or prior.get('state') == 'READY':
                    self.journal.save_task('workflow-continuation', now=self._now(), state='COMPLETE',
                        result={'state': 'READY' if result.get('continue_work') else 'IDLE',
                                'token': token, 'run_id': self.run_id, 'previous_run': prior.get('run_id')})
            summary['session']=result.get('session')
            summary['target_session']=result.get('target_session')
            closed = self.journal.finish(self.run_id, now=self._now(), state=state, result=summary)
            if (closed or {}).get('result', {}).get('reason') == 'TARGET_CLOSE_EVIDENCE_CHANGED':
                result.update(state='PARTIAL', run_outcome='WAITING', reason='TARGET_CLOSE_EVIDENCE_CHANGED',
                              target_close_required=False)
                result.pop('target_close_witness', None)
            # Attribute the failed time without changing who attested a successful delivery.
            if failed_scope:
                result['session'], result['target_session'] = failed_scope
            self.observing = False
            return {**result, 'run_id': self.run_id, 'steps': self.steps}

    def _run(self, download):
        self.continuation_units = []
        self.delivery_slice_seconds = None
        self.defer_backup = False
        self.archive_candidate = False
        self.frozen_archive_tail = False
        self.planning_deadline = None
        self.archive_deadline = None
        self.archive_slice_deadline = None
        self.evening_finance_pending = False
        self.s4_backup_retry_at = None
        self.s4_cutoff = None
        schedule = self._schedule()
        if schedule['state'] != 'READY' and self.settings.raw['market']['enabled']:
            self._step('calendar', lambda: self.data.ensure_calendar(
                self._now().date().isoformat(), download=download,
                budget_seconds=self._data_budget()))
            schedule = self._schedule()
        day = schedule.get('completed_session')
        if schedule['state'] != 'READY' or not day:
            self._report()
            return {'state': 'WAITING_DATA', 'reason': 'CALENDAR_NOT_READY'}
        if self.scheduled and self.observing:
            self._resume_budget_capture(schedule)
        accounts, account_errors, due = [], {}, {}
        s4_pending = False
        for row in self._accounts():
            account = row['account_id']
            try:
                narrow = getattr(self.ledger, 'revision_state', None)
                current = narrow(account) if callable(narrow) else self.ledger.pending_work(account)
                pending = current.get('pending_freeze')
                if pending:
                    confirmation = self.ledger.recover_freeze_confirmation(account, pending['target_session'])
                    if confirmation['state'] not in {'APPLIED', 'ALREADY_APPLIED', 'SKIPPED'}:
                        account_errors[account] = confirmation
                        self.steps.append({'step': 'freeze-confirm:' + account, **confirmation})
                        s4_pending |= row.get('strategy_id') == 'S4'
                        continue
                if row.get('strategy_id') != 'S4' and current['simulation_start_session']:
                    accounts.append(account)
            except Exception as exc:
                account_errors[account] = safe_error(exc)
                self._step('account-inspect:' + account,
                           lambda a=account: account_errors[a])
        target = schedule.get('planning_target')
        self.report_target = target
        registered_s4 = s4_options(self.settings) if self.scheduled and target and not s4_pending else None
        if registered_s4 and schedule.get('plan_allowed') and any(
                r['account_id'] == registered_s4[0] for r in self._accounts()):
            self.s4_cutoff = aware_time(target + 'T09:00:00+08:00')
        def register_cutoff():
            if (not s4_pending and self.scheduled and target and s4_options(self.settings)
                    and self._now() >= aware_time(target + 'T09:00:00+08:00')
                    and any(row['account_id'] == s4_options(self.settings)[0] for row in self._accounts())):
                key = 's4-cutoff:' + target
                if not any(item['step'] == key and item.get('state') in SUCCESS for item in self.steps):
                    if self._remaining() <= 0:
                        self.continuation_units.append([key, 'cutoff_due'])
                    self._step(key, lambda: cutoff_receipt(self, target) or {'state': 'SKIPPED'}, cooldown=False)
        register_cutoff()
        if self.scheduled and self._planning_window(schedule, accounts) is not None:
            self.planning_deadline = aware_time(target + 'T09:00:00+08:00')
        optional = None
        def checkpoint(*, resume):
            nonlocal optional
            if s4_pending or not self.scheduled or not download or not schedule.get('plan_allowed'):
                return
            try:
                prepared = prepare_evening(self, day, target, resume_slice=resume)
                if prepared and prepared.get('advanced'):
                    self.continuation_units.append(['s4', target, prepared.get('progress_key')])
                if (prepared and not optional and (prepared.get('decision_ready')
                        or prepared.get('directories_required')
                        and prepared.get('directories_complete') == prepared['directories_required'])):
                    self.single_s4_slice = True
                    try:
                        optional = self._combined_evening(day, schedule, download)
                    finally:
                        self.single_s4_slice = False
            except (RuntimeError, ValueError, KeyError, OSError) as exc:
                error = safe_error(exc)
                self._observe('strategy_four', lambda: error, session=day, target_session=target)
        checkpoint(resume=False)
        if (self.scheduled and schedule.get('plan_allowed') and s4_options(self.settings)
                and self.planning_deadline):
            self._settle_before_discovery(schedule, accounts, download)
            checkpoint(resume=True)
        self.archive_candidate = bool(self.scheduled and download and not account_errors
            and s4_options(self.settings) and self.due_reuse)
        collected = self._collect(day, accounts, target, download)
        if (self.scheduled and download and schedule.get('plan_allowed') and target
                and self._planning_window(schedule, accounts) is not None):
            missing = _unfinished_pool(collected)
            while (missing and self._remaining() > PLAN_TIME_RESERVE_SECONDS + MANUAL_BACKUP_SLICE_SECONDS
                   and (self._planning_window(self._schedule(), accounts) or 0)
                   > PLAN_TIME_RESERVE_SECONDS + MANUAL_BACKUP_SLICE_SECONDS):
                checkpoint(resume=True)
                following = self._collect(day, accounts, target, download, suffix=':pool-continuation')
                still_missing = _unfinished_pool(following)
                collected = following
                if not still_missing < missing:
                    break
                missing = still_missing
        archive_current = collected and collected.get('reason') == 'ARCHIVE_INPUTS_CURRENT'
        self.frozen_archive_tail = False
        if archive_current:
            s4 = s4_options(self.settings)[0]
            frozen = self.ledger.get_plan_header(s4, target_session=target)
            if frozen:
                self.frozen_archive_tail = self._review_frozen_tail(day, target, accounts)
                archive_current = self.frozen_archive_tail
        if archive_current:
            self._report(phase='report_plan')
            archive = self._backup(day)
            pending = self.ledger.pending_workflow_backups()
            if archive.get('state') in SUCCESS and pending and self._remaining() > 5:
                archive = self._finish_pending_backup(pending, day)
            status = self._report_planning() or {}
            waiting = (archive.get('state') not in SUCCESS or self.ledger.pending_workflow_backups()
                       or any(s.get('state') not in SUCCESS for s in self.steps)
                       or status.get('state') in {'PENDING', 'WAITING_EVIDENCE', 'MISSED_PENDING'})
            reason = ('COMPLETE_WITH_S4_MISSED_CUTOFF' if not waiting and status.get('state') == 'MISSED_CUTOFF'
                      else 'ARCHIVE_INPUTS_CURRENT')
            return {'state': 'PARTIAL' if waiting else 'COMPLETE', 'session': day,
                    'target_session': target, 'reason': reason}
        month = schedule.get('last_completed_month_end')
        if month and self.settings.raw['market']['enabled']:
            key = 'month-end:' + month
            previous = self.journal.get_task(key)
            if not previous or previous['state'] != 'COMPLETE':
                month_result = self._observe('month_end', lambda: self._step(key,
                    lambda: self.data.refresh_month_end(month, accounts=accounts,
                        download=download, budget_seconds=self._data_budget())),
                    session=month, target_session=target)
                if month_result.get('completion') and month != day:
                    self._collect(day, accounts, target, download, suffix=':new-pool')
        # A change confined to one account must not send the others back through
        # historical recovery. Recheck the live guard before each skipped action.
        archive_rows = {}
        if (self.archive_candidate and isinstance(self.ledger, LedgerService)
                and collected and collected.get('completion') and target):
            archive_rows = (self.journal.get_task('archive-finance:' + day + ':' + target) or {}).get('result', {})

        def terminal_account(account):
            if account not in archive_rows:
                return False
            try:
                market = self._collection_guard()
                if not market or not self.settings.report.is_file():
                    return False
                now = self._now()
                key = archive_finance.certificate(self, account, day, target,
                    self.ledger.revision_state(account), market, now)
                return archive_finance.fresh(self, archive_rows[account], key, now, account, target)
            except (ValueError, OSError, KeyError, TypeError):
                return False

        # Newly collected facts can invalidate an already FINAL statement. Persist
        # that boundary before bounded recovery so a restart cannot lose later days.
        for account in accounts:
            try:
                if (terminal_account(account) or
                        self.due_reuse is not None and self.due_reuse.confirmed_empty(account, schedule)):
                    due[account] = []
                    continue
                if self.settings.raw['execution']['enabled']:
                    refreshed = self._refresh_inputs(account, day)
                    if refreshed['state'] not in SUCCESS:
                        account_errors[account] = refreshed
                        continue
                due[account] = self._due(account, schedule)
            except Exception as exc:
                account_errors[account] = safe_error(exc)
                self._step('account-inputs:' + account, lambda a=account: account_errors[a])
        blocked = set(account_errors)
        maximum = self.settings.raw['schedule'].get('max_sessions_per_run', 20)
        planned_days = {d for dates in due.values() for d in dates}
        processed_days, attempted = set(), set()
        if self.settings.raw['execution']['enabled']:
            pending = {a: list(dates) for a, dates in due.items()}
            while self._remaining() > 0:
                first = {a: dates[0] for a, dates in pending.items() if dates and a not in blocked}
                if not first:
                    break
                old_day = min(first.values())
                if old_day not in processed_days and len(processed_days) >= maximum:
                    break
                active = [a for a, first_day in first.items() if first_day == old_day]
                if old_day != day:
                    self._collect(old_day, active, target, download, historical=True)
                for account in active:
                    if (account, old_day) in attempted:
                        self.steps.append({'step': f'settle:{old_day}:{account}', 'state': 'WAITING',
                                           'reason': 'ACCOUNT_RECOVERY_NO_PROGRESS'})
                        blocked.add(account)
                        continue
                    # Historical supplementation can discover a revision after the
                    # first scan. Save its full range before replacing this day's
                    # statement, including on the last day of this run's budget.
                    if old_day != day and self.settings.raw['market']['enabled']:
                        refreshed = self._refresh_inputs(account, day)
                        if refreshed['state'] not in SUCCESS:
                            account_errors[account] = refreshed
                            blocked.add(account)
                            continue
                        earlier = refreshed.get('restate_from')
                        if earlier and earlier < old_day:
                            revised = self._due(account, schedule)
                            if revised and revised[0] < old_day:
                                pending[account] = revised
                                planned_days.update(revised)
                                continue
                            self.steps.append({'step': f'settle:{old_day}:{account}', 'state': 'WAITING',
                                               'reason': 'ACCOUNT_RECOVERY_POSITION_UNCONFIRMED'})
                            blocked.add(account)
                            continue
                    attempted.add((account, old_day))
                    processed_days.add(old_day)
                    settlement_state = self._observe('settlement', lambda a=account, d=old_day:
                        self._step('settle:' + d + ':' + a, lambda: self._settle_day(a, d),
                            fingerprint=lambda: self._failure_fingerprint(a, d, 'settle')),
                        session=old_day, account_id=account)['state']
                    if settlement_state != 'COMPLETE':
                        blocked.add(account)
                    else:
                        pending[account].pop(0)
                        checkpoint(resume=True)
                        marker = self.ledger.revision_state(account).get('restate_from')
                        if marker and marker < old_day:
                            pending[account] = self._due(account, schedule)
                            planned_days.update(pending[account])
        window = self._planning_window(schedule, accounts) if self.scheduled else None
        scheduler = self.settings.raw['schedule']
        # A cold stage can consume this run's budget. Leave another calendar
        # check and enough foreground time to resume an outstanding plan.
        continuation_reserve = (scheduler.get('max_run_seconds', 3600)
                                + scheduler['awake_check_minutes'] * 60 + PLAN_TIME_RESERVE_SECONDS)
        plan_first = (window is not None
                      and (window <= continuation_reserve
                           or self._remaining() < COLD_REPORT_SECONDS + PLAN_TIME_RESERVE_SECONDS))
        four_account_evening = self.scheduled and schedule.get('plan_allowed') and s4_options(self.settings)
        if not plan_first and not four_account_evening:
            self._report()
        # Use a fresh real clock after data/settlement: crossing 09:00 cannot backdate plans.
        schedule = self._schedule()
        if schedule['state'] != 'READY':
            self._step('planning-calendar', lambda: {
                'state': 'WAITING_CALENDAR', 'reason': 'PLANNING_CALENDAR_NOT_READY'})
        def model_last(account):
            try:
                return self.ledger.get_account_policy(account,
                    schedule['planning_target']).get('definition', {}).get('uses_model', True)
            except Exception:
                return True
        prioritize_model = (plan_first and window is not None and
                            min(window, self._remaining()) >= PLAN_TIME_RESERVE_SECONDS)
        for account in sorted(accounts if schedule['state'] == 'READY' else [],
                              key=model_last, reverse=prioritize_model and not four_account_evening):
            try:
                if account in account_errors or account in blocked or terminal_account(account):
                    continue
                if self._due(account, schedule):
                    continue
                planning = self._schedule()
                result = self._observe('plan', lambda a=account, s=planning: self._plan_step(a, s),
                    session=planning.get('completed_session'),
                    target_session=planning.get('planning_target'), account_id=account)
                if four_account_evening and download and self._remaining() > 5:
                    checkpoint(resume=True)
                if self.due_reuse is not None and result.get('state') not in SUCCESS:
                    self.due_reuse.invalidate(account)
            except Exception as exc:
                if self.due_reuse is not None:
                    self.due_reuse.invalidate(account)
                account_errors[account] = safe_error(exc)
                self._step('account-plan:' + account, lambda a=account: account_errors[a])
        window = self._planning_window(self._schedule(), accounts) if self.scheduled else None
        register_cutoff()
        reserve_next_tick = (window is not None and window <= continuation_reserve
                             and self._finance_can_advance(schedule, accounts))
        if reserve_next_tick:
            deferred = {'state': 'WAITING', 'reason': 'PLANNING_WINDOW_RESERVED'}
            self._observe('report_plan', lambda: deferred)
            self.steps.append({'step': 'report', **deferred})
        elif not four_account_evening or not accounts:
            self._report(phase='report_plan')
        if accounts or (self.scheduled and s4_options(self.settings)):
            try:
                if (not s4_pending and self.scheduled and (not reserve_next_tick or four_account_evening and self._remaining() >= 5)
                        and (not optional or optional.get('state') != 'FROZEN')):
                    optional = self._combined_evening(day, schedule, download) or optional
                if optional and optional.get('next_retry_at'):
                    self.s4_backup_retry_at = aware_time(optional['next_retry_at'])
                # Planning and the S4 opportunity precede archive work. External waits
                # may lend their time to the backup up to their earliest retry.
                self.evening_finance_pending = bool(four_account_evening and self._finance_can_advance(self._schedule(), accounts))
            except (ValueError, OSError, KeyError, RuntimeError) as exc:
                self.steps.append({'step': 's4-protection', **safe_error(exc)})
            if four_account_evening and not reserve_next_tick:
                current = self._schedule()
                if self._report_waits_for_plans(current, accounts):
                    deferred = {'state': 'WAITING', 'reason': 'PLANNING_WINDOW_RESERVED'}
                    self._observe('report_plan', lambda: deferred)
                    self.steps.append({'step': 'report', **deferred})
                else:
                    if (not self.evening_finance_pending and not blocked and not account_errors
                            and all(self.ledger.get_plan_header(a, target_session=target) for a in accounts)):
                        self.frozen_archive_tail = self._review_frozen_tail(day, target, accounts)
                    self._report(phase='report_plan')
        reasons = [{'kind': 'WAITING_FREEZE_CONFIRMATION' if v.get('state') == 'WAITING_FREEZE_CONFIRMATION'
                    else 'ACCOUNT_UNAVAILABLE', 'account_id': a} for a, v in account_errors.items()]
        for account in accounts:
            try:
                if not terminal_account(account) and self._due(account, schedule):
                    reasons.append({'kind': 'ACCOUNT_RECOVERY_PENDING', 'account_id': account})
            except Exception:
                reasons.append({'kind': 'ACCOUNT_UNAVAILABLE', 'account_id': account})
        if accounts:
            try:
                self.defer_backup = reserve_next_tick
                backup = self._backup(day)
                if four_account_evening and backup and backup.get('reason') == 'RUN_BUDGET_EXHAUSTED':
                    try:
                        self._defer_budget_capture(day, target)
                    except Exception as exc:
                        self.steps.append({'step': 'budget-capture', **safe_error(exc)})
                if (four_account_evening and backup and backup.get('state') in SUCCESS
                        and callable(getattr(self.ledger, 'pending_workflow_backups', None))):
                    pending = self.ledger.pending_workflow_backups()
                    while pending and self._remaining() > 5:
                        prior_count = len(pending)
                        if self._finish_pending_backup(pending, day).get('state') not in SUCCESS:
                            break
                        pending = self.ledger.pending_workflow_backups()
                        if len(pending) >= prior_count:
                            break
            except Exception as exc:
                error = safe_error(exc)
                self._step('backup-input', lambda: error)
        run_exhausted = self._remaining() <= 0 or len(planned_days) > maximum
        exhausted = run_exhausted or any(step.get('budget_exhausted') for step in self.steps)
        waiting = bool(reasons or exhausted or any(step.get('state') not in SUCCESS for step in self.steps))
        primary = {'state': 'PARTIAL' if waiting else 'COMPLETE', 'session': day,
                   'target_session': schedule.get('planning_target'),
                   'budget_exhausted': exhausted, 'run_budget_exhausted': run_exhausted,
                   'reasons': reasons}
        try:
            if optional is None:
                # A previously sealed A can also be current when a later round finally
                # obtains S4 evidence. Deliver that new revision in this round.
                follow = (self.scheduled and primary['state'] == 'COMPLETE' and accounts
                          and not self.defer_backup and s4_options(self.settings) is not None)
                versions = self._versions() if follow else None
                optional_primary = primary
                if (four_account_evening and follow and schedule.get('plan_allowed')
                        and callable(getattr(self.ledger, 'check_workflow_capture', None))
                        and self.ledger.frozen_plan_receipt(s4_options(self.settings)[0],
                            target_session=schedule['planning_target'])['state'] == 'ABSENT'):
                    optional_primary = {**primary, 'state': 'PARTIAL'}
                optional = optional_round(self, optional_primary, download)
                if follow and optional and self._versions() != versions:
                    if self.due_reuse is not None:
                        self.due_reuse.invalidate()
                    first_step = len(self.steps)
                    self._report(phase='report_plan')
                    self._backup(day)
                    for account in accounts:
                        if self._due(account, schedule):
                            reasons.append({'kind': 'ACCOUNT_RECOVERY_PENDING', 'account_id': account})
                    if reasons or any(step.get('state') not in SUCCESS for step in self.steps[first_step:]):
                        primary['state'] = 'PARTIAL'
                    if self._remaining() <= 0:
                        primary.update(state='PARTIAL', budget_exhausted=True, run_budget_exhausted=True)
        except Exception as exc:
            safe_error(exc)
            if optional is None:
                optional = {'state': 'FAILED', 'reason': 'S4_OBSERVATION_FAILED'}
            else:
                primary['state'] = 'PARTIAL'
                reasons.append({'kind': 'POST_S4_REPORT_OR_BACKUP_PENDING'})
        register_cutoff()
        if any(step['step'].startswith('s4-cutoff:') and step['state'] not in SUCCESS for step in self.steps):
            primary['state'] = 'PARTIAL'
        if optional is not None:
            primary['strategy_four'] = compact(optional)
            if optional.get('advanced') and optional.get('progress_key') and not optional.get('next_retry_at'):
                self.continuation_units.append(['s4', target, optional['progress_key']])
        if self.scheduled and self.report_target and s4_options(self.settings):
            status = self._report_planning() or {}
            pending_backups = self.ledger.pending_workflow_backups()
            if pending_backups:
                primary['state'] = 'PARTIAL'
                reasons.extend({'kind': 'BACKUP_CAPTURED_PENDING', 'backup_id': row['backup_id']}
                               for row in pending_backups)
            if status.get('state') == 'MISSED_CUTOFF' and primary['state'] == 'COMPLETE':
                primary['reason'] = 'COMPLETE_WITH_S4_MISSED_CUTOFF'
            elif status.get('state') in {'PENDING', 'MISSED_PENDING', 'WAITING_EVIDENCE'}:
                primary['state'] = 'PARTIAL'
        if (self.scheduled and download and primary["state"] == "COMPLETE"
                and self.settings.raw["market"]["enabled"] and target == self._now().date().isoformat()
                and 9 <= self._now().hour < 18 and self._remaining() >= 50):
            from china_stock_sim.market.pools import prewarm_month_end_history
            from china_stock_sim.runtime.recording import emit_event
            try:
                warm = prewarm_month_end_history(self.root, target, clock=self.clock,
                                                  budget_seconds=min(120, self._remaining()-5))
                if warm:
                    primary["month_end_prewarm"] = warm
                    emit_event("market.month_end_prewarm", target_session=target, state=warm["state"],
                               requests_this_run=warm["requests_this_run"])
            except (OSError, ValueError, RuntimeError):
                primary["month_end_prewarm"] = {"state": "WAITING_DATA", "reason": "PREWARM_UNAVAILABLE"}
        return primary
