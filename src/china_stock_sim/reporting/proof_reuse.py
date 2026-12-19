"""Recover writer-side display and inventory projections after a ctime-only change."""

import re
import sqlite3
from contextlib import closing
from time import monotonic

from china_stock_sim.ledger import decision_evidence as evidence
from china_stock_sim.ledger.backup_links import identity as link_identity
from china_stock_sim.ledger.backup_links import owned_regular
from china_stock_sim.ledger.backup_verification import IndexRows
from china_stock_sim.ledger.document_objects import file_identity
from china_stock_sim.ledger.kernel import EvidenceChanged, digest
from china_stock_sim.ledger.maintenance import _verified_backup_file
from china_stock_sim.ledger.report_inputs import ReportDeferred
from china_stock_sim.ledger.store import readonly_connection


class ReportProofReuse:
    """Keep physical digest reads bounded and share them only within one report."""

    def __init__(self):
        self.hashes = {}
        self.documents = set()

    def recover(self, root, kind, key, deadline):
        if kind not in {'public_plan_summary', 'strategy_decision', 'strategy_index_binding'}:
            return False
        scope = evidence._SCOPE.get()
        if not scope or not scope['persist'] or scope['root'] != str(root.resolve()):
            return False
        files = self._refresh(root, kind, key, deadline)
        if not files:
            return False
        # The inventory consumes per-document references independently. Only
        # promote projections whose bytes this report has already authenticated.
        evidence._metric('archive_bindings_recovered' if kind == 'strategy_index_binding' else 'report_proofs_recovered')
        for item in files:
            path = item['path']
            if not path.startswith('data/plans/') or not item.get('content_hash'):
                continue
            if deadline is not None and monotonic() >= deadline:
                break
            for business_only in (False, True):
                doc = digest([path, item['content_hash'], business_only])
                if doc not in self.documents and len(self.documents) < 4096:
                    self.documents.add(doc)
                    if self._refresh(root, 'backup_document_references', doc, deadline, already_read=True):
                        evidence._metric('inventory_projections_recovered')
        return True

    def _refresh(self, root, kind, key, deadline, *, already_read=False):
        identity = evidence._validation_key(root, kind, key)
        proof = evidence._receipt(root, identity)
        if not proof or proof.get('kind') != kind or proof.get('content_hash') != key:
            return None
        deps = proof.get('dependencies')
        if not isinstance(deps, list) or not 0 < len(deps) <= 4096:
            return None
        try:
            updated = []
            changed = False
            for item in deps:
                if deadline is not None and monotonic() >= deadline:
                    if already_read:
                        return None
                    raise ReportDeferred('REPORT_BUDGET_EXHAUSTED')
                name = item['path']
                before = item['file_identity']
                stamp = file_identity(owned_regular(root, name))
                if stamp != before:
                    if stamp[:4] != before[:4]:
                        return None
                    token = (name, tuple(stamp))
                    expected = item['sha256']
                    if self.hashes.get(token) != expected:
                        if already_read:
                            return None
                        chains = evidence.scope_link_chains(root)
                        current = link_identity(owned_regular(root, name))
                        if current['stamp'] != stamp:
                            raise EvidenceChanged(name)
                        if evidence._chain_reaches(root, chains, before, current, expected):
                            evidence._metric('report_link_proof_hits')
                        else:
                            verified = _verified_backup_file(root, name, expected)
                            if verified['file_identity'] != stamp:
                                raise EvidenceChanged(name)
                            evidence._metric('proof_rehash_bytes', stamp[2])
                        if len(self.hashes) < 4096:
                            self.hashes[token] = expected
                    changed = True
                updated.append({**item, 'file_identity': stamp})
            if not changed:
                return None
            # Require every nested storage object to have its own authenticated
            # entry before refreshing the enclosing wrapper metadata.
            files = evidence._project_cached_files({'dependencies': updated, 'details': {'files': deps}})
            details = proof.get('details')
            if kind == 'backup_document_references':
                info, = evidence._project_cached_files({'dependencies': files, 'details': {'files': [details['info']]}})
                details = {**details, 'info': info}
            evidence.remember_validation(root, kind, key, files, details=details)
            if evidence.cached_validation(root, kind, key, persistent_only=True):
                return files
        except EvidenceChanged as exc:
            if not already_read:
                raise ReportDeferred('REPORT_INPUT_CHANGED') from exc
        except (KeyError, OSError, TypeError, ValueError, RecursionError):
            # An unusable receipt leaves the full existing validator in charge.
            return None
        return None

def prepare_archive_bindings(root, backup_id, deadline):
    """Find already verified decision bindings in one immutable capture before sealing."""
    if not re.fullmatch(r'daily-workflow-[0-9a-f]{64}', backup_id):
        return
    # This is optional preparation. Leave most of the slice to the authoritative
    # inventory, including captures with no reusable receipts.
    now = monotonic()
    stop = now + min(15, max(0, deadline - now) / 10)
    if stop <= now:
        return
    reuse = ReportProofReuse()
    try:
        path = owned_regular(root, f'data/backups/ledger/{backup_id}/ledger.sqlite3')
        with closing(readonly_connection(path)) as db, evidence.verification_scope(root, persist=True):
            db.execute('BEGIN')
            policies = IndexRows(db, 'account_policies')
            plans = IndexRows(db, 'plans')
            attempts = IndexRows(db, 'model_attempts')
            decisions = IndexRows(db, 'strategy_decisions')
            rows = db.execute('SELECT account_id,id FROM strategy_decisions ORDER BY rowid DESC LIMIT 128')
            for account, identity in rows:
                if monotonic() >= stop:
                    break
                decision = decisions[account, identity]
                # This is only a hint for an existing fixed-key receipt. The backup
                # still selects the authoritative policy and checks the actual key.
                key = digest({'decision': decision, 'policy': policies[account, decision['policy_id']],
                              'plan': plans.get((account, decision.get('plan_id'))),
                              'attempts': [attempts.get((account, i)) for i in decision.get('model_attempt_ids', [])]})
                if not evidence.cached_validation(root, 'strategy_index_binding', key, persistent_only=True):
                    reuse.recover(root, 'strategy_index_binding', key, stop)
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, ReportDeferred):
        # The normal inventory diagnoses absent, changed or corrupt evidence.
        return
