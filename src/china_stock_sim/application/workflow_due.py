"""Reuse fully checked empty recovery work within one automatic invocation."""

from datetime import time
from sqlite3 import Error as SQLiteError
from time import monotonic

from china_stock_sim.application.archive_finance import scheduling_identity
from china_stock_sim.common.policies import policy_digest
from china_stock_sim.ledger.decision_evidence import verification_identity
from china_stock_sim.market.storage import read_json, write_json
from china_stock_sim.runtime.recording import emit_event

DISCLOSURE_KINDS = frozenset({"disclosure", "disclosure_coverage", "disclosure_document"})
PROOF_VERSION = 2
UNCHANGED_CONFLICT_VERSION = 3


class WorkflowDueReuse:
    def __init__(self, workflow):
        self.workflow = workflow
        self.empty = {}
        self.hits = 0

    @staticmethod
    def _boundary(now, schedule):
        return (now.date(), now.time() >= time(9), now.time() >= time(18, 10),
                schedule['state'], schedule.get('completed_session'),
                schedule.get('planning_target'), tuple(schedule['trading_sessions']))

    def _position(self, account, schedule, checkpoint):
        app = self.workflow
        if app._remaining() <= 0:
            return None
        now = app._now()
        ledger = app.ledger.workflow_due_guard(account)
        market = app.market.statement_changes(checkpoint, knowledge_cutoff=now.isoformat())
        changes = market.get('changes') if market else None
        if changes and all(isinstance(row, (tuple, list)) and len(row) == 3
                           and row[0] in DISCLOSURE_KINDS for row in changes):
            target = schedule.get('planning_target')
            if target and any(spec.id == account for spec in app.settings.accounts):
                policy = app.ledger.get_account_policy(account, target)
                if policy['policy']['strategy_id'] in {'S1', 'S1-LT', 'LLM-Daily'}:
                    market = {**market, 'changes': []}
        boundary = self._boundary(now, schedule)
        final = app._now()
        if (ledger is None or market is None or final < now
                or self._boundary(final, schedule) != boundary):
            return None
        return boundary, ledger, market

    def invalidate(self, account=None):
        if account is None:
            self.empty.clear()
        else:
            self.empty.pop(account, None)

    def _checkpoint(self, account):
        return self.workflow.root / 'data/state/workflow/due' / (policy_digest(account) + '.json')

    def _key(self, position):
        boundary, ledger, _ = position
        return policy_digest([boundary[0].isoformat(), *boundary[1:], ledger])

    def confirmed_empty(self, account, schedule):
        app = self.workflow
        if not app.scheduled or not app.run_id or not hasattr(app.market, 'statement_changes'):
            return False
        began = monotonic()
        reason = self._check_proof(account, schedule)
        emit_event('workflow.due_proof', account_id=account, session=schedule.get('completed_session'),
                   target_session=schedule.get('planning_target'), reason=reason, reviewed_dates=0,
                   active_ms=round((monotonic() - began) * 1000))
        return reason == 'PROOF_REUSED'

    def _check_proof(self, account, schedule):
        app = self.workflow
        try:
            path = self._checkpoint(account)
            if not path.is_file() or path.stat().st_size > 2_000_000:
                return 'NO_CURRENT_PROOF'
            envelope = read_json(path)
            proof = envelope['proof']
            version = proof.get('version')
            if (version not in (PROOF_VERSION, UNCHANGED_CONFLICT_VERSION)
                    or (version == UNCHANGED_CONFLICT_VERSION
                        and not (isinstance(proof.get('files'), dict) and proof['files']))
                    or envelope['sha256'] != policy_digest(proof)
                    or proof['account'] != account or proof['validator'] != scheduling_identity(verification_identity())):
                return 'NO_CURRENT_PROOF'
            position = self._position(account, schedule, proof['token'])
            if not position or position[2]['changes'] is None:
                return 'MARKET_CHANGES_INCOMPLETE'
            if position[2]['changes']:
                return 'RELEVANT_OR_UNKNOWN_CHANGE'
            if self._key(position) != proof['position']:
                return 'ACCOUNT_OR_WINDOW_CHANGED'
            if not app.market.statement_dependencies_unchanged(proof['files']):
                return 'ORIGINAL_EVIDENCE_CHANGED'
            after = self._position(account, schedule, position[2]['token'])
            if (not after or after[:2] != position[:2] or after[2]['changes'] != []
                    or app._remaining() <= 0):
                return 'RECHECK_REQUIRED'
            self.empty[account] = (*after, proof['files'])
            self.hits += 1
            return 'PROOF_REUSED'
        except (OSError, SQLiteError, AttributeError, ValueError, RuntimeError, TypeError, KeyError):
            return 'PROOF_UNAVAILABLE'

    def check(self, account, schedule):
        app = self.workflow
        if not (callable(getattr(app.ledger, 'workflow_due_guard', None))
                and callable(getattr(app.market, 'statement_changes', None))
                and callable(getattr(app.market, 'statement_dependencies_unchanged', None))):
            return app._calculate_due(account, schedule)
        previous = self.empty.pop(account, None)
        try:
            position = self._position(account, schedule, previous[2]['token'] if previous else None)
            if (previous and position and position[:2] == previous[:2]
                    and position[2]['changes'] == []
                    and app.market.statement_dependencies_unchanged(previous[3])):
                final = self._position(account, schedule, position[2]['token'])
                if (final and final[:2] == position[:2] and final[2]['changes'] == []
                        and app._remaining() > 0):
                    self.empty[account] = (*final, previous[3])
                    self.hits += 1
                    return []
        except (OSError, SQLiteError, ValueError, KeyError, TypeError, RuntimeError):
            position = None
        if position is None:
            return app._calculate_due(account, schedule)
        checked = {'files': {}, 'complete': False}
        due = app._calculate_due(account, schedule, checked=checked)
        if due or not checked['complete']:
            return due
        try:
            after = self._position(account, schedule, position[2]['token'])
            files = checked['files']
            if (after and after[:2] == position[:2] and after[2]['changes'] == []
                    and app.market.statement_dependencies_unchanged(files)):
                self.empty[account] = (*after, files)
                if app.scheduled and app.run_id:
                    version = UNCHANGED_CONFLICT_VERSION if checked.get('unchanged_event_conflict') else PROOF_VERSION
                    proof = {'version': version, 'validator': scheduling_identity(verification_identity()), 'account': account, 'position': self._key(after),
                             'token': after[2]['token'], 'files': files}
                    write_json(self._checkpoint(account), {'proof': proof, 'sha256': policy_digest(proof)})
        except (OSError, SQLiteError, ValueError, KeyError, TypeError, RuntimeError):
            pass
        return due
