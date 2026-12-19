"""Local decision documents and execution binding; no strategy implementation imports."""

import hashlib
import json
import os
import re
import tempfile
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path, PurePosixPath

from china_stock_sim.common.decisions import (
    normalize_decision_ref,
    validate_decision_core,
    validate_provenance,
)
from china_stock_sim.common.fees import ExecutionSupportError, number
from china_stock_sim.common.sizing import intent_quantity
from china_stock_sim.config import local_path
from china_stock_sim.ledger import backup_proofs, validator_release
from china_stock_sim.ledger.document_objects import document_layout, read_document_bytes
from china_stock_sim.ledger.kernel import (
    EvidenceChanged,
    LedgerError,
    canonical,
    digest,
    reject_credentials,
)
from china_stock_sim.market.contracts import aware_time
from china_stock_sim.market.quality import normalize_code

_UNIT_FILES = ContextVar('archive_unit_files', default=None)
_ARCHIVE_DOCUMENT_BYTES = ContextVar('archive_document_bytes', default=None)


@contextmanager
def archive_unit_files(root):
    files = {}
    token = _UNIT_FILES.set((Path(root), files))
    raw_token = _ARCHIVE_DOCUMENT_BYTES.set((Path(root), OrderedDict()))
    try:
        yield files
    finally:
        _ARCHIVE_DOCUMENT_BYTES.reset(raw_token)
        _UNIT_FILES.reset(token)


def _unit_files(root, dependencies):
    capture = _UNIT_FILES.get()
    if capture is None or Path(root) != capture[0]:
        return
    for dep in dependencies:
        path, stamp = dep['path'], dep['file_identity']
        if capture[1].setdefault(path, stamp) != stamp:
            raise EvidenceChanged(path)


_SCOPE = ContextVar('ledger_verification_scope', default=None)
_DOCUMENTS = OrderedDict()
_VALIDATIONS = OrderedDict()
_BACKUP_MEMORY = OrderedDict()
_MAX_BACKUP_MEMORY_BYTES = 4 * 1024 * 1024
_DOCUMENT_STAMPS = OrderedDict()
_DOCUMENT_BYTES = 0
_MAX_CACHE_BYTES = 64 * 1024 * 1024
_MAX_DOCUMENT_BYTES = 128 * 1024 * 1024
_RULE_CACHE = None
_REBIND_KINDS = frozenset({'frozen_plan_header', 'strategy_decision', 'strategy_index_binding',
    'plan_decision', 'public_plan_summary', 'opaque_evidence_object', 'backup_archive_layout_v2',
    'backup_document_references'})

# Partitioned eviction: bulk identity receipts must not evict expensive semantic
# proofs. _VALIDATIONS remains one OrderedDict for lookup compatibility; quotas
# are enforced per partition at every store/trim. Unlisted kinds default to the
# semantic partition so a new kind is never silently dropped into bulk eviction.
_BULK_CACHE_KINDS = frozenset({'opaque_evidence_object', 'archive_source_bytes'})
_SEMANTIC_CACHE_CAP = 2048
_BULK_CACHE_CAP = 512
_SEMANTIC_CACHE_BYTES = 192 * 1024 * 1024
_BULK_CACHE_BYTES = 48 * 1024 * 1024
_CACHE_PARTS = {'semantic': [0, 0], 'bulk': [0, 0]}
_CACHE_SIZES = {}
_SCOPE_RAW_CACHE_BYTES = 256 * 1024 * 1024


def _cache_partition(kind):
    return 'bulk' if kind in _BULK_CACHE_KINDS else 'semantic'


def _proof_size(proof):
    return len(json.dumps(proof, ensure_ascii=False, separators=(',', ':'), default=str).encode())


def _cache_drop(key):
    info = _CACHE_SIZES.pop(key, None)
    if _VALIDATIONS.pop(key, None) is not None and info is not None:
        part, size = info
        _CACHE_PARTS[part][0] -= 1
        _CACHE_PARTS[part][1] -= size


def _recount_cache():
    _CACHE_SIZES.clear()
    for part in _CACHE_PARTS.values():
        part[0] = part[1] = 0
    for key, proof in _VALIDATIONS.items():
        part = _cache_partition(proof.get('kind'))
        size = _proof_size(proof)
        _CACHE_SIZES[key] = (part, size)
        _CACHE_PARTS[part][0] += 1
        _CACHE_PARTS[part][1] += size


def _trim_validations():
    if _CACHE_PARTS['semantic'][0] + _CACHE_PARTS['bulk'][0] != len(_VALIDATIONS):
        _recount_cache()  # direct manipulation (tests/clear) only loses accounting
    for part, cap, budget in (('semantic', _SEMANTIC_CACHE_CAP, _SEMANTIC_CACHE_BYTES),
                              ('bulk', _BULK_CACHE_CAP, _BULK_CACHE_BYTES)):
        count, size = _CACHE_PARTS[part]
        if count <= cap and size <= budget:
            continue
        for key in list(_VALIDATIONS):
            proof = _VALIDATIONS.get(key)
            if proof is None or _cache_partition(proof.get('kind')) != part:
                continue
            info = _CACHE_SIZES.get(key)
            ksize = info[1] if info is not None else _proof_size(proof)
            _cache_drop(key)
            count -= 1
            size -= ksize
            if count <= cap and size <= budget:
                break


def _cache_store(identity, proof):
    previous = _CACHE_SIZES.get(identity)
    if previous is not None and identity in _VALIDATIONS:
        part, size = previous
        _CACHE_PARTS[part][0] -= 1
        _CACHE_PARTS[part][1] -= size
    part = _cache_partition(proof.get('kind'))
    size = _proof_size(proof)
    _VALIDATIONS[identity] = proof
    _VALIDATIONS.move_to_end(identity)
    _CACHE_SIZES[identity] = (part, size)
    _CACHE_PARTS[part][0] += 1
    _CACHE_PARTS[part][1] += size
    _trim_validations()


@contextmanager
def verification_scope(root, *, persist=False):
    """Reuse immutable checks; only an explicit writing operation may save receipts."""
    previous = _SCOPE.get()
    if (previous is not None and previous['root'] == str(Path(root).resolve())
            and previous['persist'] == persist):
        yield previous['metrics']
        return
    scope = {'root': str(Path(root).resolve()), 'persist': persist,
             'touched': (previous['touched'] if previous is not None
                         and previous['root'] == str(Path(root).resolve()) else OrderedDict()),
             'raw_cache': OrderedDict(),
             'metrics': previous['metrics'] if previous is not None else {
                 'full_checks': 0, 'cache_hits': 0, 'bytes_read': 0, 'receipts_written': 0}}
    token = _SCOPE.set(scope)
    try:
        yield scope['metrics']
    finally:
        _SCOPE.reset(token)


def _metric(key, amount=1):
    scope = _SCOPE.get()
    if scope is not None:
        scope['metrics'][key] = scope['metrics'].get(key, 0) + amount


def _touch_fixed(root, kind, identity):
    scope = _SCOPE.get()
    if (scope is not None and kind in _REBIND_KINDS
            and scope['root'] == str(Path(root).resolve())
            and identity not in scope['touched'] and len(scope['touched']) < 4096):
        # First-used execution/report proofs survive later bulk opaque checks.
        # This is only a bounded, in-memory candidate list, never validation.
        scope['touched'][identity] = kind


def _stamp(path):
    stat = path.stat()
    if not path.is_file():
        raise ValueError('证据不是常规文件')
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def verification_identity():
    """Bind derived receipts to the actual validator implementation and dependencies."""
    global _RULE_CACHE
    names = ('__init__.py', 'common/validator_sources.py', 'ledger/decision_evidence.py', 'ledger/strategy_decisions.py', 'ledger/trading.py',
             'ledger/evidence.py', 'ledger/freeze_witness.py', 'ledger/model_retry.py',
             'ledger/kernel.py', 'common/decisions.py', 'common/wire.py',
             'common/fees.py', 'common/sizing.py', 'config.py', 'ledger/statement_inputs.py',
             'market/statement_fingerprint.py', 'market/service.py', 'market/events.py',
             'market/repository.py', 'market/raw_validation.py', 'market/storage.py',
             'market/statement_changes.py',
             'market/evidence.py', 'market/freshness.py', 'market/calendar.py', 'market/quality.py',
             'market/tax_facts.py', 'ledger/document_objects.py',
             'common/evidence_objects.py', 'ledger/maintenance.py', 'ledger/schema.py',
             'ledger/plan_storage.py', 'ledger/queries.py', 'common/strategy_transitions.py', 'ledger/account_policies.py',
             'ledger/backup_links.py', 'ledger/backup_proofs.py', 'ledger/backup_verification.py', 'ledger/archive_rules.py',
             'common/event_accounting_scope.py', 'ledger/statements.py')
    if _RULE_CACHE is None:
        from china_stock_sim.common.validator_sources import rule_bytes, sealed_rules
        hashes = {name: hashlib.sha256(rule_bytes(name)).hexdigest() for name in names}
        identity = digest({'verification_schema': 1, 'sources': hashes, 'seal_rules': sealed_rules()})
        if identity == validator_release.EQUIVALENT_VALIDATOR:
            identity = validator_release.PRIOR_VALIDATOR
        _RULE_CACHE = tuple(hashes.items()), identity
    return _RULE_CACHE[1]


# These two report operations validate only immutable ledger documents. The
# decision verifier has no market argument; report._plan_audit calls its plan
# verifier without a market. Trading and archive callers never enter this scope.
_REPORT_DOCUMENT_RULE = ContextVar('report_document_rule', default=None)
_REPORT_DOCUMENT_KINDS = frozenset({'public_plan_summary', 'strategy_decision'})


@lru_cache(maxsize=1)
def _report_document_rule(full_rule):
    from china_stock_sim.common.validator_sources import sealed_rules, source_bytes

    if not _RULE_CACHE or _RULE_CACHE[1] != full_rule:
        return full_rule
    hashes = dict(_RULE_CACHE[0])
    # Market export builds archive inventories. Neither immutable display
    # operation calls it. All ledger readers, dependencies and seal rules remain.
    del hashes['market/evidence.py']
    del hashes['market/repository.py']  # A live observation reader is not a document verifier.
    for name in ('market/contracts.py', 'reporting/audit.py', 'reporting/strategy_four.py'):
        hashes[name] = hashlib.sha256(source_bytes(name)).hexdigest()
    rule = digest({'scope': 'report-immutable-documents', 'sources': hashes, 'seal_rules': sealed_rules()})
    return validator_release.COMPATIBLE_REPORT_DOCUMENTS.get(rule, rule)


@contextmanager
def report_document_scope():
    token = _REPORT_DOCUMENT_RULE.set(_report_document_rule(verification_identity()))
    try:
        yield
    finally:
        _REPORT_DOCUMENT_RULE.reset(token)


def _validator_for(kind):
    if kind in _REPORT_DOCUMENT_KINDS:
        rule = _REPORT_DOCUMENT_RULE.get()
        if rule is not None:
            return rule
    current = verification_identity()
    if kind in ('backup_document_references', 'strategy_index_binding'):
        return validator_release.COMPATIBLE_INVENTORY.get(current, current)
    return current


def _receipt_path(root, identity):
    from china_stock_sim.ledger.backup_links import owned_regular

    return owned_regular(root, 'data/state/verification/' + identity + '.json')


def _receipt(root, identity):
    """A malformed derived receipt is ignored; it can never turn failure into success."""
    try:
        path = _receipt_path(root, identity)
        if not path.is_file() or path.stat().st_size > 2_000_000:
            return None
        before = _stamp(path)
        raw = path.read_bytes()
        value = json.loads(raw)
        if _stamp(path) != before:
            return None
        if not isinstance(value, dict) or not isinstance(value.get('verification'), dict):
            return None
        body = value['verification']
        if body.get('kind') == backup_proofs.KIND:
            _metric('backup_proof_bytes_read', len(raw))
        if value.get('sha256') != digest(body) or body.get('identity') != identity:
            return None
        if body.get('state') != 'VERIFIED' or body.get('validator') != _validator_for(body.get('kind')):
            return None
        if (body.get('format') == backup_proofs.FORMAT
                and path.stat().st_size > backup_proofs.MAX_ROOT_BYTES):
            return None
        return body
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None


def _save_receipt(root, identity, **data):
    scope = _SCOPE.get()
    if scope is None or not scope['persist'] or scope['root'] != str(Path(root).resolve()):
        return False
    if data.get('kind') == backup_proofs.KIND:
        from china_stock_sim.common.validator_sources import require_current
        require_current()
    body = {'identity': identity, 'state': 'VERIFIED', 'validator': _validator_for(data.get('kind')),
            'recorded_at': datetime.now(timezone.utc).isoformat(), **data}
    raw = (json.dumps({'verification': body, 'sha256': digest(body)},
                      ensure_ascii=False, sort_keys=True) + '\n').encode()
    limit = (backup_proofs.MAX_ROOT_BYTES if data.get('format') == backup_proofs.FORMAT
             else 2_000_000)
    if len(raw) > limit:
        _metric('receipt_scale_rejections')
        return False
    try:
        path = _receipt_path(root, identity)
        path.parent.mkdir(parents=True, exist_ok=True)
        path = _receipt_path(root, identity)
        descriptor, temporary = tempfile.mkstemp(prefix='.verification-', dir=path.parent)
        try:
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            from china_stock_sim.common.validator_sources import release_current
            if not release_current():
                # A mixed process may finish its business transaction. Its
                # derived validation must never reach the next process.
                return False
            os.replace(temporary, path)
            _metric('receipts_written')
            if data.get('kind') == backup_proofs.KIND:
                _metric('backup_proof_bytes_written', len(raw))
            return True
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    except (OSError, ValueError):
        # A cache failure must not change a completed validation or financial result.
        _metric('receipt_write_failures')
        return False


def _document_key(root, relative, expected, stamp):
    return digest({'kind': 'business_document', 'root': str(Path(root).resolve()),
                   'path': relative, 'content_hash': expected,
                   'file_identity': stamp, 'validator': verification_identity()})


def _remember_document_stamp(root, relative, expected, stamp):
    key = (str(Path(root).resolve()), relative, expected)
    _DOCUMENT_STAMPS[key] = stamp
    _DOCUMENT_STAMPS.move_to_end(key)
    while len(_DOCUMENT_STAMPS) > 4096:
        _DOCUMENT_STAMPS.popitem(last=False)


def _remember_document(key, body, info, size):
    global _DOCUMENT_BYTES
    if size > _MAX_CACHE_BYTES // 4:
        return
    old = _DOCUMENTS.pop(key, None)
    if old:
        _DOCUMENT_BYTES -= old[2]
    _DOCUMENTS[key] = deepcopy(body), deepcopy(info), size
    _DOCUMENT_BYTES += size
    while len(_DOCUMENTS) > 128 or _DOCUMENT_BYTES > _MAX_CACHE_BYTES:
        _, (_, _, removed) = _DOCUMENTS.popitem(last=False)
        _DOCUMENT_BYTES -= removed


def _validation_key(root, kind, content_hash):
    return digest({'root': str(Path(root).resolve()), 'kind': kind,
                   'content_hash': content_hash, 'validator': _validator_for(kind)})


def scope_link_chains(root):
    """Index the writer's journal once per stable snapshot in this scope."""
    scope = _SCOPE.get()
    if scope is None or scope['root'] != str(Path(root).resolve()):
        return {}
    from china_stock_sim.ledger import backup_link_journal
    current = backup_link_journal.stamp(root)
    cached = scope.get('link_journal')
    if cached is not None and cached[0] == current:
        return cached[1]
    records = backup_link_journal.load(root) if current is not None else []
    if current != backup_link_journal.stamp(root):
        return {}
    chains = _journal_chains(records)
    scope['link_journal'] = (current, chains)
    return chains


def _journal_chains(records):
    chains = {}
    for record in records:
        try:
            key = tuple(record['old']['stamp'][:2])
            chains.setdefault(key, []).append(record)
        except (KeyError, TypeError, ValueError):
            continue
    return chains


def _chain_reaches(root, chains, old_stamp, current, checksum):
    """Walk writer-verified hops old_stamp -> current; every hop keeps sha/mode/stamp[:4].

    The final hop is re-anchored against the live source exactly like a single-hop
    transition. Ambiguous branches, missing hops or any mismatch reject the chain.
    """
    from china_stock_sim.ledger.backup_links import identity as link_identity
    from china_stock_sim.ledger.backup_links import owned_regular
    records = chains.get(tuple(old_stamp[:2]))
    if not records:
        return False
    walk = list(old_stamp)
    last = None
    for _ in range(64):
        if walk == current['stamp']:
            if last is None:
                return False
            try:
                return (current['mode'] == last['new']['mode']
                        and link_identity(owned_regular(root, last['source'])) == last['new'])
            except (OSError, ValueError):
                return False
        matches = [r for r in records if r['old']['stamp'] == walk]
        if len(matches) != 1 or matches[0]['sha256'] != checksum:
            return False
        if last is not None and matches[0]['old'] != last['new']:
            return False
        last = matches[0]
        if last['new']['stamp'][:4] != walk[:4] or last['new']['mode'] != last['old']['mode']:
            return False
        walk = last['new']['stamp']
    return False


def _archive_same_bytes(root, proof):
    """Recover one stale semantic receipt using its verified physical bytes."""
    from china_stock_sim.ledger.backup_links import owned_regular
    from china_stock_sim.ledger.maintenance import _verified_backup_file

    scope = _SCOPE.get()
    capture = _UNIT_FILES.get()
    if (not proof or capture is None or capture[0] != Path(root)
            or not scope or not scope['persist'] or scope['root'] != str(Path(root).resolve())):
        return None
    dependencies = proof.get('dependencies')
    if not isinstance(dependencies, list) or not 0 < len(dependencies) <= 4096:
        return None
    try:
        updated = []
        changed = []
        for item in dependencies:
            name, checksum = item['path'], item['sha256']
            if (not re.fullmatch('[0-9a-f]{64}', checksum)
                    or item.get('storage_format') and not item.get('storage_dependencies')):
                return None
            stamp = _stamp(owned_regular(root, name))
            if item['file_identity'] != stamp:
                if stamp[2] != item['file_identity'][2]:
                    return None
                changed.append((name, checksum, stamp))
            updated.append({**item, 'file_identity': stamp})
        if not changed:
            return None
        # Writer-verified transition chains can rebind ctime-only drift without
        # rehashing: every hop keeps sha256/mode/stamp[:4] and the final hop is
        # re-anchored against the live source. Any unwitnessed change keeps the
        # original bounded rehash path below.
        witnessed = False
        chains = scope_link_chains(root)
        if chains:
            from china_stock_sim.ledger.backup_links import identity as link_identity
            by_path = {item['path']: item for item in dependencies}
            try:
                witnessed = all(
                    _chain_reaches(root, chains, by_path[name]['file_identity'],
                                   link_identity(owned_regular(root, name)), checksum)
                    for name, checksum, stamp in changed)
            except (OSError, ValueError, KeyError):
                witnessed = False
        size = sum(stamp[2] for _, _, stamp in changed)
        if not witnessed:
            # Each backup slice has at most its enclosing writer's allowance.
            spent = scope.get('archive_rehash_bytes', 0)
            if spent + size > 64 * 1024 * 1024:
                return None
            scope['archive_rehash_bytes'] = spent + size
        # This also requires every nested storage object in the original receipt.
        files = _project_cached_files({'dependencies': updated, 'details': {'files': dependencies}})
        if not witnessed:
            for name, checksum, stamp in changed:
                if _verified_backup_file(root, name, checksum)['file_identity'] != stamp:
                    raise EvidenceChanged(name)
        for item in files:
            if _stamp(owned_regular(root, item['path'])) != item['file_identity']:
                raise EvidenceChanged(item['path'])
        _save_receipt(root, proof['identity'], kind=proof['kind'], content_hash=proof['content_hash'],
                      dependencies=files, details=proof.get('details'))
        _metric('archive_semantic_reuses')
        _metric('archive_dependency_bytes', size)
        if witnessed:
            _metric('archive_witnessed_rebinds')
        return {**proof, 'dependencies': files}
    except (EvidenceChanged, BlockingIOError, InterruptedError, TimeoutError):
        raise
    except (OSError, KeyError, TypeError, ValueError, IndexError, RecursionError):
        return None


def check_sealed_proof(root, content_hash, backup_id, *, expired, rejected=None):
    """Explicit verification writer. Ordinary read and restore keep strict guards."""
    from china_stock_sim.ledger.backup_links import identity as link_identity
    from china_stock_sim.ledger.backup_links import owned_regular
    from china_stock_sim.ledger.maintenance import _verified_backup_file

    scope = _SCOPE.get()
    if not scope or not scope['persist'] or scope['root'] != str(Path(root).resolve()):
        return cached_validation(root, backup_proofs.KIND, content_hash, persistent_only=True), None
    key = _validation_key(root, backup_proofs.KIND, content_hash)
    proof = _receipt(root, key)
    if proof and 'format' not in proof:
        return cached_validation(root, backup_proofs.KIND, content_hash, persistent_only=True), None
    if (not proof or proof.get('kind') != backup_proofs.KIND or proof.get('content_hash') != content_hash
            or proof.get('format') != backup_proofs.FORMAT or proof.get('archive_id') != backup_id):
        return False, None
    if not backup_proofs.rules_current(proof):
        return False, None
    signature = digest(proof)
    if rejected == signature:
        return False, signature

    def verify_bytes(item, stamp, relative):
        # The copy writer already hashes large source bytes. Its current, exact
        # inode receipt can also attest the physical bytes of this archive alias.
        if stamp[2] >= 1024 * 1024:
            try:
                source = owned_regular(root, relative)
                source_key = digest([relative, item['sha256']])
                witness = _receipt(root, _validation_key(root, 'archive_source_bytes', source_key))
                if (witness and witness.get('kind') == 'archive_source_bytes'
                        and witness.get('content_hash') == source_key
                        and witness.get('dependencies') == [{'path': relative, 'sha256': item['sha256'],
                                                             'file_identity': stamp}]
                        and link_identity(source)['stamp'] == stamp):
                    if link_identity(owned_regular(root, item['path']))['stamp'] != stamp:
                        raise EvidenceChanged(item['path'])
                    _metric('backup_recheck_copy_receipts')
                    return
            except (FileNotFoundError, NotADirectoryError):
                pass
        info = _verified_backup_file(root, item['path'], item['sha256'])
        if info['file_identity'] != stamp:
            raise EvidenceChanged(item['path'])
        _metric('backup_recheck_bytes', stamp[2])

    def save(value):
        return _save_receipt(root, key, **{k: v for k, v in value.items()
                             if k not in {'identity', 'state', 'validator', 'recorded_at'}})
    try:
        result = backup_proofs.refresh_current(root, proof, verify_bytes=verify_bytes,
                                              save_root=save, expired=expired, metric=_metric)
    except (EvidenceChanged, BlockingIOError, InterruptedError, TimeoutError):
        raise
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        result = False
    if result is True:
        backup_proofs.index_verified_proof(root, proof)
        _metric('backup_proof_hits')
    elif not result:
        _metric('backup_proof_misses')
    return result, signature


def cached_validation(root, kind, content_hash, *, persistent_only=False):
    """Reuse semantic validation only while every verified dependency is unchanged."""
    from china_stock_sim.ledger.backup_links import owned_regular

    identity = _validation_key(root, kind, content_hash)
    def current(proof):
        if not proof or proof.get('kind') != kind or proof.get('content_hash') != content_hash:
            return False
        if kind == backup_proofs.KIND and not backup_proofs.rules_current(proof):
            return False
        if kind == backup_proofs.KIND and 'format' in proof:
            return (proof.get('identity') == identity
                    and proof.get('validator') == verification_identity()
                    and backup_proofs.current(root, proof, metric=_metric))
        dependencies = proof.get('dependencies')
        if not isinstance(dependencies, list) or len(dependencies) > 4096:
            return False
        try:
            return all(_stamp(owned_regular(root, d['path'])) == d['file_identity'] for d in dependencies)
        except (OSError, KeyError, TypeError, ValueError):
            return False
    # Segmented proofs require their published root. A small, fully verified
    # read-only result may retain the legacy memory optimization under its own
    # total encoded-size budget; it never masquerades as durable publication.
    proof = _VALIDATIONS.get(identity)
    if persistent_only or (kind == backup_proofs.KIND
                           and not (proof or {}).get('memory_only_backup')):
        proof = None
    if not current(proof):
        # A separate backup writer may have atomically rebound the durable proof.
        # Reload it once, using every ordinary guard, without writing from a reader.
        proof = _receipt(root, identity)
        if (kind in _REPORT_DOCUMENT_KINDS and _REPORT_DOCUMENT_RULE.get() is not None
                and not current(proof)):
            token = _REPORT_DOCUMENT_RULE.set(None)
            try:
                full_key = _validation_key(root, kind, content_hash)
                full = _receipt(root, full_key)
            finally:
                _REPORT_DOCUMENT_RULE.reset(token)
            if current(full):
                # Both exact keys were used. Give each a chance at the next bounded link rebind.
                _touch_fixed(root, kind, full_key)
                proof = {**full, 'identity': identity, 'validator': _validator_for(kind)}
                _save_receipt(root, identity, kind=kind, content_hash=content_hash,
                              dependencies=proof['dependencies'], details=proof.get('details'))
        if not current(proof):
            if (kind in {'strategy_decision', 'strategy_index_binding'} and _UNIT_FILES.get()
                    and proof and proof.get('kind') == kind and proof.get('content_hash') == content_hash):
                proof = _archive_same_bytes(root, proof)
                if proof is None:
                    return False
            elif kind == backup_proofs.KIND:
                _metric('backup_proof_misses')
                return False
            else:
                return False
    _cache_store(identity, proof)
    if kind == backup_proofs.KIND:
        if proof.get('memory_only_backup') and identity in _BACKUP_MEMORY:
            _BACKUP_MEMORY.move_to_end(identity)
            _metric('backup_proof_memory_hits')
        else:
            _BACKUP_MEMORY.pop(identity, None)
    _metric('cache_hits')
    if kind == backup_proofs.KIND:
        _metric('backup_proof_hits')
    _touch_fixed(root, kind, identity)
    if _UNIT_FILES.get() is not None:
        _unit_files(root, proof.get('dependencies', ()))
    return True


def validation_details(root, kind, content_hash):
    """Read details only after checking the proof and every current dependency."""
    if not cached_validation(root, kind, content_hash):
        return None
    return deepcopy(_VALIDATIONS[_validation_key(root, kind, content_hash)].get('details'))


def _remember_backup_memory(root, header, files):
    from china_stock_sim.ledger.backup_links import identity as link_identity
    from china_stock_sim.ledger.backup_links import owned_regular

    dependencies, size, archive = [], 0, None
    for original in files:
        item = backup_proofs._item(original)
        owner = backup_proofs._archive_id(item['path'])
        if archive is None:
            archive = owner
        if archive != owner:
            return
        if link_identity(owned_regular(root, item['path']))['stamp'] != item['file_identity']:
            raise EvidenceChanged(item['path'])
        if dependencies is None:
            continue
        size += len(canonical(item).encode()) + 1
        if len(dependencies) >= 4096 or size > 2_000_000:
            dependencies = None
            continue
        dependencies.append(item)
    if not dependencies:
        return
    proof = {**header, 'dependencies': dependencies, 'memory_only_backup': True}
    size = len(canonical(proof).encode())
    if size > 2_000_000:
        return
    # Keep the established _VALIDATIONS.clear() cold-read behavior. The separate
    # map only accounts for bytes; it owns no proof or dependency objects.
    for key in list(_BACKUP_MEMORY):
        if not (_VALIDATIONS.get(key) or {}).get('memory_only_backup'):
            _BACKUP_MEMORY.pop(key, None)
    key = header['identity']
    _BACKUP_MEMORY[key] = size
    _BACKUP_MEMORY.move_to_end(key)
    _cache_store(key, proof)
    while len(_BACKUP_MEMORY) > 8 or sum(_BACKUP_MEMORY.values()) > _MAX_BACKUP_MEMORY_BYTES:
        expired, _ = _BACKUP_MEMORY.popitem(last=False)
        _cache_drop(expired)
    _touch_fixed(root, backup_proofs.KIND, key)


def remember_validation(root, kind, content_hash, files, *, details=None, persist=True):
    if kind == backup_proofs.KIND:
        identity = _validation_key(root, kind, content_hash)
        scope = _SCOPE.get()
        writable = (persist and scope is not None and scope['persist']
                    and scope['root'] == str(Path(root).resolve()))
        from china_stock_sim.common.validator_sources import sealed_rules
        details = {**(details or {}), 'sealed_rules': sealed_rules()}
        header = {'identity': identity, 'kind': kind, 'content_hash': content_hash,
                  'state': 'VERIFIED', 'validator': verification_identity(), 'details': details}
        if not writable:
            _remember_backup_memory(root, header, files)
            return
        proof = backup_proofs.remember(root, header, files,
            save_root=(lambda value: _save_receipt(root, identity,
                **{key: val for key, val in value.items()
                   if key not in {'identity', 'state', 'validator', 'recorded_at'}})) if writable else None,
            metric=_metric)
        if proof is not None:
            _BACKUP_MEMORY.pop(identity, None)
            _cache_store(identity, proof)
            _touch_fixed(root, kind, identity)
        return
    dependencies = []
    for info in files:
        if 'file_identity' in info:
            if _stamp(local_path(root, info['path'])) != info['file_identity']:
                raise EvidenceChanged(info['path'])
            dependencies.append(dict(info))
            continue
        key = (str(Path(root).resolve()), info['path'], info['content_hash'])
        stamp = _DOCUMENT_STAMPS.get(key)
        if stamp is None:
            return  # A bounded metadata eviction only loses this optimization.
        try:
            if _stamp(local_path(root, info['path'])) != stamp:
                raise EvidenceChanged(info['path'])
        except (BlockingIOError, InterruptedError, TimeoutError):
            raise
        except OSError:
            raise LedgerError('INTEGRITY_ERROR', '核验过程中业务证据缺失', path=info['path']) from None
        dependencies.append({**info, 'file_identity': stamp})
    if _UNIT_FILES.get() is not None:
        _unit_files(root, dependencies)
    identity = _validation_key(root, kind, content_hash)
    proof = {'identity': identity, 'kind': kind, 'content_hash': content_hash,
             'state': 'VERIFIED', 'validator': _validator_for(kind), 'dependencies': dependencies,
             'details': details}
    _cache_store(identity, proof)
    _touch_fixed(root, kind, identity)
    if persist:
        _save_receipt(root, identity, kind=kind, content_hash=content_hash,
                      dependencies=dependencies, details=details)


def rebind_verified_dependencies(root, transitions, *, max_receipts=4096, max_bytes=64 * 1024 * 1024,
                                 journal=()):
    """Move only exact, writer-verified filesystem identities in fixed-key proofs.

    This optimization is confined to an explicit persistent writer scope. It
    never validates a new document, upgrades a stale validator, or changes a
    proof's semantic details. Every unaffected dependency must still be valid.
    """
    from china_stock_sim.ledger.backup_links import identity as link_identity
    from china_stock_sim.ledger.backup_links import owned_regular

    scope = _SCOPE.get()
    root = Path(root).resolve()
    stats = {'state': 'SKIPPED', 'scanned': 0, 'read_bytes': 0, 'rebound': 0,
             'priority_candidates': 0, 'priority_rebound': 0,
             'memory_rebound': 0, 'invalid': 0, 'write_failures': 0, 'truncated': False}
    if scope is None or not scope['persist'] or scope['root'] != str(root):
        return stats
    approved = {}
    for record in transitions:
        try:
            old, new = record['old'], record['new']
            if (old['stamp'][:4] != new['stamp'][:4] or old['mode'] != new['mode']
                    or not re.fullmatch('[0-9a-f]{64}', record['sha256'])
                    or link_identity(owned_regular(root, record['source'])) != new):
                continue
            approved[tuple(old['stamp'])] = record
        except (OSError, ValueError, KeyError, TypeError):
            continue
    if not approved and not journal:
        return stats
    chains = _journal_chains(journal) if journal else {}
    validator = verification_identity()

    def valid_header(proof):
        if not isinstance(proof, dict) or proof.get('state') != 'VERIFIED':
            return False
        kind, original_rule = proof.get('kind'), proof.get('validator')
        if kind not in _REBIND_KINDS:
            return False
        if kind in ('backup_document_references', 'strategy_index_binding'):
            if original_rule != _validator_for(kind):
                return False
        elif original_rule != validator and (
                kind not in _REPORT_DOCUMENT_KINDS or original_rule != _report_document_rule(validator)):
            return False
        return proof.get('identity') == digest({'root': str(root), 'kind': kind,
            'content_hash': proof.get('content_hash'), 'validator': original_rule})

    def project(proof):
        if not valid_header(proof):
            return None
        files = proof.get('dependencies')
        if not isinstance(files, list) or len(files) > 4096:
            return None
        changed = False
        updated = []
        for item in files:
            path = owned_regular(root, item['path'])
            current = link_identity(path)
            old = item['file_identity']
            if current['stamp'] == old:
                updated.append(deepcopy(item))
                continue
            record = approved.get(tuple(old))
            if (record is None or current != record['new']
                    or item.get('sha256', record['sha256']) != record['sha256']):
                # Journal chains cover hops verified in earlier slices/backups;
                # every hop keeps sha/mode/stamp[:4] and the last hop re-anchors
                # against the live source. Any doubt rejects the whole proof.
                checksum = item.get('sha256')
                if (chains and isinstance(checksum, str)
                        and _chain_reaches(root, chains, old, current, checksum)):
                    updated.append({**deepcopy(item), 'file_identity': current['stamp']})
                    changed = True
                    continue
                return None
            updated.append({**deepcopy(item), 'file_identity': current['stamp']})
            changed = True
        if not changed:
            return None
        # Nested storage layout is metadata too; only already-bound dependencies
        # can supply its replacement. The persistent details object is untouched.
        by_path = {item['path']: item for item in updated}
        for item in updated:
            for dependency in item.get('storage_dependencies', []):
                known = by_path.get(dependency['path'])
                if known is None or known.get('sha256') != dependency.get('sha256'):
                    return None
                dependency['file_identity'] = known['file_identity']
        return {**proof, 'dependencies': updated}

    # In-memory proofs are separately checked, including any newer than disk.
    for key, proof in list(_VALIDATIONS.items()):
        try:
            replacement = project(proof)
            if replacement is not None:
                _cache_store(key, replacement)
                stats['memory_rebound'] += 1
        except (OSError, ValueError, KeyError, TypeError):
            pass
    for key, stamp in list(_DOCUMENT_STAMPS.items()):
        if key[0] == str(root) and tuple(stamp) in approved:
            _DOCUMENT_STAMPS.pop(key, None)
    # _DOCUMENTS and business-document receipt keys include the full old stamp;
    # they naturally miss. Explicit full reads retain all original checks.
    directory = root / 'data/state/verification'
    if directory.is_symlink() or not directory.is_dir():
        return stats

    def candidates():
        # Preserve first-use priority for execution/report guards, even when
        # retained backup roots together exceed the shared scan-byte budget.
        for identity, kind in scope['touched'].items():
            if kind not in {'opaque_evidence_object', backup_proofs.KIND}:
                yield directory / (identity + '.json'), True
        # Backup roots have their own bounded index. They cannot be crowded out
        # by thousands of unrelated document receipts in the flat directory.
        for identity in backup_proofs.candidate_keys(root, limit=max_receipts):
            yield directory / (identity + '.json'), True
        for identity, kind in scope['touched'].items():
            if kind in {'opaque_evidence_object', backup_proofs.KIND}:
                yield directory / (identity + '.json'), True
        with os.scandir(directory) as entries:
            for entry in entries:
                yield Path(entry.path), False

    visited = set()

    def consume_segment(size):
        if stats['read_bytes'] + size > max_bytes:
            stats['truncated'] = True
            return False
        stats['read_bytes'] += size
        return True

    def save_segmented(proof):
        return _save_receipt(root, proof['identity'],
            **{key: value for key, value in proof.items()
               if key not in {'identity', 'state', 'validator', 'recorded_at'}})

    try:
        for path, priority in candidates():
            if stats['scanned'] >= max_receipts:
                stats['truncated'] = True
                break
            stats['scanned'] += 1
            stats['priority_candidates'] += priority
            if path.name in visited:
                continue
            visited.add(path.name)
            if not path.name.endswith('.json'):
                continue
            try:
                if path.is_symlink() or not path.is_file():
                    stats['invalid'] += 1
                    continue
                size = path.stat().st_size
                if size > 2_000_000:
                    stats['invalid'] += 1
                    continue
                if stats['read_bytes'] + size > max_bytes:
                    stats['truncated'] = True
                    break
                stats['read_bytes'] += size
                before = _stamp(path)
                envelope = json.loads(path.read_bytes())
                proof = envelope['verification']
                if (envelope.get('sha256') != digest(proof)
                        or path.name != proof.get('identity', '') + '.json'
                        or _stamp(path) != before):
                    stats['invalid'] += 1
                    continue
                if proof.get('kind') == backup_proofs.KIND and 'format' in proof:
                    if not valid_header(proof):
                        stats['invalid'] += 1
                        continue
                    replacement = backup_proofs.rebind(root, proof, approved,
                        save_root=save_segmented, consume=consume_segment, metric=_metric)
                    if replacement is False:
                        stats['write_failures'] += 1
                    elif replacement is not None:
                        stats['rebound'] += 1
                        stats['priority_rebound'] += priority
                        _cache_store(replacement['identity'], replacement)
                        _metric('backup_proof_rebound')
                    continue
                replacement = project(proof)
                if replacement is not None:
                    prior_writes = scope['metrics']['receipts_written']
                    _save_receipt(root, replacement['identity'], kind=replacement['kind'],
                        validator=replacement['validator'], content_hash=replacement['content_hash'],
                        dependencies=replacement['dependencies'], details=replacement.get('details'))
                    written = scope['metrics']['receipts_written'] - prior_writes
                    stats['rebound'] += written
                    stats['priority_rebound'] += written if priority else 0
                    stats['write_failures'] += not written
                    _cache_store(replacement['identity'], replacement)
            except backup_proofs.ProofLimit:
                if stats['truncated']:
                    break
                stats['invalid'] += 1
            except backup_proofs.ProofWriteError:
                stats['write_failures'] += 1
                _metric('backup_proof_write_failures')
            except (OSError, ValueError, KeyError, TypeError, RecursionError):
                stats['invalid'] += 1
    except (OSError, ValueError):
        stats['state'] = 'CACHE_UNAVAILABLE'
        return stats
    _trim_validations()
    stats['state'] = 'PARTIAL' if stats['truncated'] or stats['write_failures'] else 'COMPLETE'
    return stats


def _project_cached_files(proof):
    """Return current physical metadata without rewriting frozen proof details."""
    known = {item['path']: item for item in proof['dependencies']}

    def project(item):
        current = known.get(item['path'])
        if (current is None or current.get('sha256') != item.get('sha256')
                or current.get('content_hash') != item.get('content_hash')):
            raise ValueError('缓存闭包文件与已验证依赖不一致')
        value = {**deepcopy(item), 'file_identity': current['file_identity']}
        if 'storage_dependencies' in value:
            value['storage_dependencies'] = [project(child) for child in value['storage_dependencies']]
        return value

    return [project(item) for item in proof['details']['files']]


def _invalid_json(_):
    raise ValueError('业务证据不允许浮点数或非有限值')


def _strict_document_digest(body):
    encoded = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('业务证据含重复字段')
        result[key] = value
    return result


def read_business_document(root, reference):
    """Read a hash-bound local business document, without creating any files."""
    relative = None
    try:
        relative, expected = reference['path'], reference['content_hash']
        if (not isinstance(relative, str) or not relative.startswith('data/plans/')
                or not relative.endswith('.json') or '..' in PurePosixPath(relative).parts
                or not isinstance(expected, str) or not re.fullmatch('[0-9a-f]{64}', expected)):
            raise ValueError('无效原件引用')
        path = local_path(root, relative)
        if not path.is_relative_to((root / 'data/plans').resolve()):
            raise ValueError('业务原件路径越界')
        layout = document_layout(root, relative, expected)
        stamp = layout['file_identity']
        if stamp[2] > _MAX_DOCUMENT_BYTES:
            raise ValueError('业务原件超出有界核验大小，须显式迁移')
        key = _document_key(root, relative, expected, [stamp, layout['storage_dependencies']])
        if _UNIT_FILES.get() is not None:
            _unit_files(root, [{'path': relative, 'file_identity': stamp}, *layout['storage_dependencies']])
        # The cache is private to one archive verification unit. Consumers get
        # a new object from the authenticated bytes, never a shared mutable body.
        scope = _ARCHIVE_DOCUMENT_BYTES.get()
        raw_cache = scope[1] if scope and Path(root) == scope[0] else None
        raw_max = _MAX_CACHE_BYTES
        raw_budget = 2 * _MAX_CACHE_BYTES
        # Within one verification scope the authenticated raw bytes may be shared
        # across units: the key binds the full file identity and every reuse
        # rechecks the layout. Larger documents stay eligible up to the read limit.
        vscope = _SCOPE.get()
        if vscope is not None and vscope['root'] == str(Path(root).resolve()) and vscope.get('raw_cache') is not None:
            raw_cache = vscope['raw_cache']
            raw_max = _MAX_DOCUMENT_BYTES
            raw_budget = _SCOPE_RAW_CACHE_BYTES
        if raw_cache is not None and key in raw_cache:
            trusted, info = raw_cache[key]
            raw_cache.move_to_end(key)
            result = json.loads(trusted)
            if document_layout(root, relative, expected) != layout:
                raise EvidenceChanged(relative)
            _remember_document_stamp(root, relative, expected, stamp)
            _metric('cache_hits')
            return result, deepcopy(info)
        cached = _DOCUMENTS.get(key)
        if cached is not None:
            _DOCUMENTS.move_to_end(key)
            _remember_document_stamp(root, relative, expected, stamp)
            _metric('cache_hits')
            if _receipt(root, key) is None:
                _save_receipt(root, key, path=relative, content_hash=expected,
                              sha256=cached[1].get('original_sha256', cached[1]['sha256']),
                              file_identity=stamp, storage_dependencies=layout['storage_dependencies'])
            return deepcopy(cached[0]), deepcopy(cached[1])
        proof = _receipt(root, key)
        raw = read_document_bytes(root, layout, max_bytes=_MAX_DOCUMENT_BYTES)
        raw_size = len(raw)
        _metric('bytes_read', raw_size)
        if _stamp(path) != stamp:
            raise EvidenceChanged(reference['path'])
        body = json.loads(raw, parse_float=_invalid_json, parse_constant=_invalid_json,
                          object_pairs_hook=_unique_object)
        raw_hash = hashlib.sha256(raw).hexdigest()
        # Larger documents cannot enter the parsed-object cache. Keep a
        # bounded immutable byte representation only after all checks pass.
        keep_raw = raw if (raw_cache is not None and _MAX_CACHE_BYTES//4 < raw_size <= raw_max) else None
        del raw
        reused = (proof is not None and proof.get('path') == relative
                  and proof.get('content_hash') == expected and proof.get('sha256') == raw_hash
                  and proof.get('file_identity') == stamp
                  and proof.get('storage_dependencies', []) == layout['storage_dependencies'])
        # Strict decoder above permits only JSON primitives with string keys,
        # rejecting floats, non-finite numbers and duplicates. No Decimal/date
        # normalization or second full-size Python object tree is needed.
        if not isinstance(body, dict) or not reused and _strict_document_digest(body) != expected:
            raise ValueError('业务证据摘要不符')
        if reused:
            _metric('cache_hits')
        else:
            reject_credentials(body)
            _metric('full_checks')
            _save_receipt(root, key, path=relative, content_hash=expected,
                          sha256=raw_hash, file_identity=stamp,
                          storage_dependencies=layout['storage_dependencies'])
        info = {'path': relative, 'content_hash': expected,
                'sha256': layout['physical_sha256'] or raw_hash}
        if layout['wrapper']:
            info.update(original_sha256=raw_hash, storage_format='cas-json-v1',
                        storage_dependencies=layout['storage_dependencies'])
        _remember_document_stamp(root, relative, expected, stamp)
        if keep_raw is not None:
            retained = sum(len(item[0]) for item in raw_cache.values())
            while raw_cache and retained + raw_size > raw_budget:
                _, (old, _) = raw_cache.popitem(last=False)
                retained -= len(old)
            raw_cache[key] = keep_raw, deepcopy(info)
        _remember_document(key, body, info, raw_size)
        return body, info
    except (LedgerError, BlockingIOError, InterruptedError, TimeoutError):
        raise
    except (KeyError, TypeError, ValueError, OSError):
        raise LedgerError('INTEGRITY_ERROR', '业务决策原件缺失、路径无效或内容损坏',
                          path=relative) from None


def business_references(value):
    """Collect documents and market references from a JSON value (not file contents)."""
    references, snapshots, observations = {}, set(), set()

    def walk(item):
        if isinstance(item, dict):
            if isinstance(item.get('path'), str) and item['path'].startswith('data/plans/'):
                expected = item.get('content_hash', PurePosixPath(item['path']).stem)
                if not isinstance(expected, str) or not re.fullmatch('[0-9a-f]{64}', expected):
                    raise LedgerError('INTEGRITY_ERROR', '业务原件引用摘要无效', path=item['path'])
                references.setdefault(item['path'], set()).add(expected)
            for key, child in item.items():
                if key in {'market_snapshot_ids', 'strategy_market_snapshot_ids', 'snapshot_ids'} and isinstance(child, (list, tuple)):
                    snapshots.update(x for x in child if isinstance(x, str))
                if key in {'snapshot_id', 'market_snapshot_id'} and isinstance(child, str):
                    snapshots.add(child)
                if key == 'observation_ids' and isinstance(child, (list, tuple)):
                    observations.update(x for x in child if isinstance(x, str))
                if key != 'path':
                    walk(child)
        elif isinstance(item, (list, tuple)):
            for child in item:
                walk(child)
        elif isinstance(item, str) and item.startswith('data/plans/'):
            references.setdefault(item, set()).add(PurePosixPath(item).stem)

    walk(value)
    return references, snapshots, observations


def document_closure(root, references, *, retain_bodies=None):
    """Verify every linked business document once; conflicting hashes/cycles fail."""
    expected = {p: set(hashes) for p, hashes in references.items()}
    visited, active, files, bodies = set(), set(), {}, {}
    snapshots, observations = set(), set()

    def visit(relative):
        if len(active) >= 64 or len(visited) + len(active) >= 4096:
            raise LedgerError('INTEGRITY_ERROR', '业务证据依赖超出有界核验范围')
        if len(expected[relative]) != 1:
            raise LedgerError('INTEGRITY_ERROR', '同一业务原件存在冲突摘要', path=relative)
        if relative in active:
            raise LedgerError('INTEGRITY_ERROR', '业务证据引用形成循环', path=relative)
        if relative in visited:
            if files[relative]['content_hash'] not in expected[relative]:
                raise LedgerError('INTEGRITY_ERROR', '业务原件摘要不一致')
            return
        active.add(relative)
        body, info = read_business_document(root, {
            'path': relative, 'content_hash': next(iter(expected[relative]))})
        files[relative] = info
        if retain_bodies is None or relative in retain_bodies:
            bodies[relative] = body
        children, child_snapshots, child_observations = business_references(body)
        del body
        snapshots.update(child_snapshots)
        observations.update(child_observations)
        for path, hashes in children.items():
            expected.setdefault(path, set()).update(hashes)
            visit(path)
        active.remove(relative)
        visited.add(relative)

    try:
        for relative in list(expected):
            visit(relative)
    finally:
        # Break the recursive function's closure cycle at traversal end.
        visit = None
    physical_files = dict(files)
    for info in files.values():
        for dependency in info.get('storage_dependencies', []):
            physical_files[dependency['path']] = dependency
    return {'files': list(physical_files.values()), 'bodies': bodies,
            'snapshots': snapshots, 'observations': observations}


def read_decision_core(root, reference):
    try:
        ref = normalize_decision_ref(reference)
        return read_business_document(root, ref['decision_core'])[0]
    except ExecutionSupportError as exc:
        raise LedgerError(exc.code, exc.message, **exc.details) from None


def _freeze_binding(core, proposal_hash):
    """Only static fields needed by freeze's independently executed authority checks."""
    context = core['input_bundle'].get('context')
    parent = context.get('parent_task') if isinstance(context, dict) else None
    return {'schema_version': 1, 'account_policy': deepcopy(core['account_policy']),
            'parent_task': ({'task_id': parent.get('task_id'),
                             'policy_transition': deepcopy(parent.get('policy_transition'))}
                            if isinstance(parent, dict) else None),
            'source_proposal_hash': proposal_hash}


def _known_freeze_binding(binding):
    return (isinstance(binding, dict) and set(binding) == {
        'schema_version', 'account_policy', 'parent_task', 'source_proposal_hash'}
        and type(binding['schema_version']) is int and binding['schema_version'] == 1
        and isinstance(binding['account_policy'], dict)
        and isinstance(binding['source_proposal_hash'], str)
        and len(binding['source_proposal_hash']) == 64
        and (binding['parent_task'] is None or isinstance(binding['parent_task'], dict)
             and set(binding['parent_task']) == {'task_id', 'policy_transition'}))


def _freeze_projection(binding, closure):
    # Do not present this narrow authority input as a complete decision core.
    return {'freeze_binding': deepcopy(binding), 'materialized': False,
            'closure': {'snapshots': sorted(closure['snapshots']),
                        'observations': sorted(closure['observations']),
                        'files': deepcopy(closure['files'])}}


def verify_plan_decision(root, payload, *, market=None, materialize=True, projection=None):
    """Check retained proposal/core/envelope without reselecting stocks or reading policy config.

    The account-policy snapshot is internally bound here. The authoritative policy
    registry and unique decision index are checked by StrategyDecisionsMixin in the same transaction.
    Only projection='freeze' omits the full core. Existing materialize=False callers
    still receive their complete core, including report and execution consumers.
    """
    try:
        if projection not in {None, 'freeze'}:
            raise ValueError('未知决策核验投影')
        mode = payload.get('provenance_mode', 'MANUAL')
        report = payload.get('validation_report', {})
        if not isinstance(report, dict) or mode not in {'MANUAL', 'STRATEGY'}:
            raise ValueError('来源模式或验证报告无效')
        if mode == 'MANUAL':
            if (payload.get('decision_ref') is not None
                    or payload.get('strategy_market_snapshot_ids') or payload.get('strategy_data_evidence')
                    or report.get('provenance_mode', 'MANUAL') != 'MANUAL'
                    or report.get('decision_ref') is not None
                    or report.get('strategy_market_snapshot_ids') or report.get('strategy_data_evidence')):
                raise ValueError('不得移除决策引用降级为人工模式')
            if 'source_proposal' in report:
                original = report['source_proposal']
                if not isinstance(original, dict) or original.get('provenance_mode', 'MANUAL') != 'MANUAL':
                    raise ValueError('验证报告来源不得降级为人工模式')
                validate_provenance(original)
            return None
        source = report['source_proposal']
        if not isinstance(source, dict):
            raise ValueError('来源提案须为对象')
        if report.get('status') != 'VALID' or report.get('provenance_mode') != 'STRATEGY':
            raise ValueError('缺少策略验证报告')
        ref = normalize_decision_ref(payload['decision_ref'])
        content_hash = digest(payload)
        if (projection == 'freeze' or not materialize) and cached_validation(root, 'plan_decision', content_hash):
            proof = _VALIDATIONS[_validation_key(root, 'plan_decision', content_hash)]
            details = proof.get('details')
            if (isinstance(details, dict) and {'snapshots', 'observations', 'files'} <= details.keys()
                    and (projection != 'freeze' or _known_freeze_binding(details.get('freeze_binding')))):
                closure = {key: deepcopy(details[key]) for key in ('snapshots', 'observations')}
                closure['files'] = _project_cached_files(proof)
                if market is not None and (closure['snapshots'] or closure['observations']):
                    if not callable(getattr(market, 'evidence_manifest', None)):
                        raise LedgerError('INTEGRITY_ERROR', '策略依赖来源缺少公开证据清单接口')
                    manifest = market.evidence_manifest(closure['snapshots'],
                                                       observation_ids=closure['observations'])
                    if manifest.get('state') != 'READY':
                        raise LedgerError('INTEGRITY_ERROR', '策略依赖来源原件无法完整核验')
                if projection == 'freeze':
                    return _freeze_projection(details['freeze_binding'], closure)
                core = read_decision_core(root, ref)
                closure['bodies'] = {ref['decision_core']['path']: core}
                return {'source_proposal': source, 'core': core, 'closure': closure,
                        'materialized': False}
        if canonical(ref) != canonical(source.get('decision_ref')) or canonical(ref) != canonical(report.get('decision_ref')):
            raise ValueError('决策引用不一致')
        core_path = ref['decision_core']['path']
        closure = document_closure(root, {core_path: {ref['decision_core']['content_hash']}},
                                   retain_bodies={core_path} if projection == 'freeze' else None)
        core = closure['bodies'][ref['decision_core']['path']]
        validate_decision_core(source, core)
        proposal_hash = digest(source)
        if proposal_hash != report.get('proposal_hash'):
            raise ValueError('来源提案摘要不符')
        for field in ['account_id', 'strategy_id', 'strategy_version', 'target_session',
                      'market_as_of', 'account_snapshot_id', 'account_revision']:
            if source[field] != payload[field]:
                raise ValueError('封存上下文与原提案不一致')
        for field in ['input_cutoff', 'generated_at']:
            if aware_time(source[field]) != aware_time(payload[field]):
                raise ValueError('封存时间与原提案不一致')
        if source.get('rebalance_task_id') != payload.get('task_id'):
            raise ValueError('父任务引用与原提案不一致')
        for destination, origin in [('strategy_market_snapshot_ids', 'market_snapshot_ids'),
                                    ('strategy_data_evidence', 'data_evidence')]:
            if (canonical(payload.get(destination, [])) != canonical(source.get(origin, []))
                    or canonical(payload.get(destination, [])) != canonical(report.get(destination, []))):
                raise ValueError('策略来源证据被更改或遗漏')
        if report.get('account_snapshot_hash') != payload.get('account_snapshot_hash'):
            raise ValueError('账户快照摘要与验证报告不一致')
        accepted, orders = report['accepted_orders'], payload['orders']
        if not isinstance(accepted, list) or not isinstance(orders, list) or len(accepted) != len(orders):
            raise ValueError('封存订单与验证报告不一致')
        seen_inputs = set()
        for order_index, (accepted_order, order) in enumerate(zip(accepted, orders)):
            for field in ['code', 'side', 'quantity', 'limit_price', 'reason', 'reserved_cash_fen',
                          'reserved_shares', 'order_index']:
                if canonical(accepted_order[field]) != canonical(order[field]):
                    raise ValueError('封存订单内容与验证报告不一致')
            index = accepted_order['input_order_index']
            if type(index) is not int or index < 0 or index in seen_inputs:
                raise ValueError('接受订单的原意图位置无效或重复')
            seen_inputs.add(index)
            intent = source['ordered_intents'][index]
            if intent['order_index'] != index or order['order_index'] != order_index:
                raise ValueError('接受订单顺序与原意图不一致')
            if (normalize_code(intent['code']) != order['code'] or intent['side'] != order['side']
                    or intent['reason'] != order['reason']
                    or canonical(intent['limit_price']) != canonical(order['limit_price'])
                    or order['order_id'] != f"{payload['plan_id']}:{order['code']}"):
                raise ValueError('接受订单不属于原始意图')
            quantity, sizing = intent_quantity(
                {**intent, 'code': normalize_code(intent['code']),
                 'price': number(intent['limit_price'], positive=True)},
                payload['account_snapshot']['positions'], payload['fee_policy'], payload['target_session'])
            if order['quantity'] != quantity or canonical(sizing) != canonical(accepted_order['sizing']):
                raise ValueError('封存数量不符合原意图的数量、预算或卖出比例')
        if canonical(report['skipped_intents']) != canonical(payload.get('skipped_intents', [])):
            raise ValueError('跳过原因与验证报告不一致')
        for skipped in report['skipped_intents']:
            matches = [index for index, intent in enumerate(source['ordered_intents'])
                       if normalize_code(intent['code']) == skipped['code']
                       and intent['side'] == skipped['side'] and intent['reason'] == skipped['reason']]
            if len(matches) != 1 or matches[0] in seen_inputs:
                raise ValueError('跳过记录不属于唯一原意图')
            seen_inputs.add(matches[0])
        expected_inputs = {i for i, intent in enumerate(source['ordered_intents']) if intent['side'] != 'HOLD'}
        if seen_inputs != expected_inputs:
            raise ValueError('验证报告遗漏或增加原始买卖意图')
        if not orders:
            expected_reason = source.get('no_order_reason') or (
                '; '.join(i['reason_code'] for i in report['skipped_intents'])
                if report['skipped_intents'] else
                '; '.join(i['reason'] for i in source['ordered_intents'] if i['side'] == 'HOLD')) or None
            if payload.get('no_order_reason') != expected_reason:
                raise ValueError('空计划原因与原提案不一致')
        if market is not None and (closure['snapshots'] or closure['observations']):
            if not callable(getattr(market, 'evidence_manifest', None)):
                raise LedgerError('INTEGRITY_ERROR', '策略依赖来源缺少公开证据清单接口')
            manifest = market.evidence_manifest(sorted(closure['snapshots']),
                                                 observation_ids=sorted(closure['observations']))
            if manifest.get('state') != 'READY':
                raise LedgerError('INTEGRITY_ERROR', '策略依赖来源原件无法完整核验')
        binding = _freeze_binding(core, proposal_hash)
        remember_validation(root, 'plan_decision', content_hash, closure['files'], details={
            'snapshots': sorted(closure['snapshots']), 'observations': sorted(closure['observations']),
            'files': closure['files'], 'freeze_binding': binding})
        if projection == 'freeze':
            return _freeze_projection(binding, closure)
        return {'source_proposal': source, 'core': core, 'closure': closure,
                'materialized': materialize}
    except LedgerError:
        raise
    except ExecutionSupportError as exc:
        raise LedgerError(exc.code, exc.message, **exc.details) from None
    except (KeyError, TypeError, ValueError, IndexError):
        raise LedgerError('INTEGRITY_ERROR', '策略决策、来源提案与冻结计划不一致') from None
