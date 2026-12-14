"""Bounded readback of current shutdown prerequisites; keep the native witness independent."""
import hashlib
import json
import re
from datetime import timedelta

from china_stock_sim.common import validator_sources
from china_stock_sim.common.fees import aware_time
from china_stock_sim.common.policies import policy_digest
from china_stock_sim.ledger.backup_links import identity, owned_regular
from china_stock_sim.scheduler.state import WorkflowJournal, capture_generation


class SummaryScopeError(ValueError):
    """Only fixed display text about an existing out-of-scope summary."""


def read_summary(settings, day, target, now):
    path = owned_regular(settings.root, 'reports/dashboard-snapshots/native-delivery-context.json')
    with path.open('rb') as stream:
        raw = stream.read(32769)
    if len(raw) > 32768:
        raise ValueError('oversize delivery summary')
    row = json.loads(raw)
    if not isinstance(row, dict):
        raise ValueError('invalid delivery summary')
    if row.get('session') != day or row.get('target_session') != target:
        raise SummaryScopeError('上次样本不属于本次账务日和计划日，请等待当前目标的交付摘要')
    sampled = aware_time(row['sampled_at'])
    if sampled < now - timedelta(minutes=5):
        raise SummaryScopeError('上次交付样本已过期，请等待新样本复核')
    if sampled > now:
        raise SummaryScopeError('交付样本晚于本次检查，请等待同一时点的有效证据')
    return row


def end_guard(root, run):
    day, ident = run['invocation']
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day) or not re.fullmatch(r'[0-9a-f]{32}', ident):
        raise ValueError('invalid process identity')
    path = owned_regular(root, f'logs/runtime/{day}/{ident}.jsonl')
    if path.exists():
        return policy_digest(identity(path))
    # The full archive verifier binds its matching immutable member. Invalidate
    # a cached membership proof when its containing archive set or bytes change.
    folder = owned_regular(root, f'data/backups/runtime/{day}')
    files = sorted(folder.glob('*.manifest.json'))
    if not files:
        raise ValueError('invocation unavailable')
    entries = {}
    for header in files:
        with owned_regular(folder, header.name).open('rb') as stream:
            raw = stream.read(2000001)
        if len(raw) > 2000000:
            raise ValueError('archive header too large')
        archive = owned_regular(root, json.loads(raw)['archive_path'])
        entries[header.name] = [identity(header), identity(archive)]
    return policy_digest(entries)


def available_end_guard(root, run):
    try:
        return end_guard(root, run)
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None


def _backup_pending_items(row, counts):
    total, unsealed, verified = (counts.get(key) for key in ('total', 'unsealed', 'verified'))
    pending = row.get('pending_count')
    # The producer counts all unsealed obligations plus one if no final-revision
    # physical copy has the required independent proof. Intermediate rechecks are separate.
    unknown = ['等待核清当期恢复点封口数和终版独立复验状态']
    if (counts.get('contract') != 'CURRENT_ARCHIVE_RECEIPTS'
            or any(type(n) is not int for n in (total, unsealed, verified, pending))
            or total < 1 or not 0 <= unsealed <= total or not 0 <= verified <= total - unsealed
            or not 1 <= pending <= unsealed + 1
            or counts.get('verification_rules_digest') != policy_digest(validator_sources.sealed_rules())):
        return unknown
    if not unsealed and verified == total:
        return unknown
    if unsealed:
        result = [f'当期 {total} 份恢复点已确认封口 {total - unsealed} 份，尚有 {unsealed} 份封口待确认']
    else:
        result = [f'当期 {total} 份恢复点均已封口']
    if pending == unsealed + 1:
        result.append('仍需 1 份终版恢复点通过当前规则的独立复验')
    elif unsealed:
        result.append('终版独立复验状态尚待确认')
    if not unsealed and total - verified > 1:
        others = total - verified - 1
        result.append(f'其余 {others} 份恢复点的额外独立复验由后台续办')
    return result


def prerequisites(settings, day, target, now, row):
    """The producer verified complete bytes; repeat only identities and current target ownership."""
    view = {k: row.get(k) for k in ('complete', 'coverage_complete', 'generation', 'delivery_versions',
            'ready_after', 'pending_count', 'necessary_end_at', 'last_delivered_at')}
    missing = row.get('missing') or []
    counts = row.get('backup_counts') if isinstance(row.get('backup_counts'), dict) else {}
    pending = []
    for field in missing:
        if isinstance(field, str) and re.fullmatch(r'(?:activation|daily|plan|report):[\w-]{1,80}', field):
            kind, who = field.split(':')
            stage = {'activation': '激活', 'daily': '日结', 'plan': '计划', 'report': '终版报告'}[kind]
            pending.append(who + ' ' + stage)
    if row.get('reason') == 'BACKUP_DELIVERY_PENDING':
        pending.extend(_backup_pending_items(row, counts))
    elif type(counts.get('unsealed')) is int and counts['unsealed'] > 0:
        pending.append(f"恢复点未封口 {counts['unsealed']} 份")
    view['pending_items'] = pending
    if row.get('complete') is not True or row.get('coverage_complete') is not True:
        return {**view, 'shutdown_ready': False, 'reason': row.get('reason') or 'DELIVERY_EVIDENCE_UNAVAILABLE'}
    if row.get('pending_count') != 0 or not row.get('necessary_end_at'):
        return {**view, 'shutdown_ready': False, 'reason': 'NECESSARY_END_PENDING'}
    try:
        from china_stock_sim.application.workflow_delivery_evidence import shutdown_dependency_paths
        gen = row['generation']
        if (not re.fullmatch(r'[0-9a-f]{64}', gen)
                or not aware_time(row['ready_after']) <= aware_time(row['necessary_end_at']) <= now):
            raise ValueError('invalid generation or business END')
        journal = WorkflowJournal(settings)
        journal_path = owned_regular(settings.root, 'data/state/workflow/journal.json')
        before = identity(journal_path)
        snapshot = journal.read_current()['evenings'][target]
        run = snapshot['last_necessary_run']
        chosen = row['verified_capture_id']
        proof = snapshot['deliveries'][chosen]['verification_receipt']
        if (proof.get('state') != 'READY' or proof.get('backup_id') != chosen
                or proof.get('verification_rules_digest') != policy_digest(validator_sources.sealed_rules())):
            raise ValueError('final independent verification rules changed')
        if (snapshot['session'] != day or run['session'] != day or run['target_session'] != target
                or run['run_id'] != row['necessary_run_id'] or run['run_outcome'] != 'COMPLETE'
                or run.get('verified_capture_id') != chosen or run.get('delivery_generation') != gen
                or capture_generation(snapshot, chosen) != run.get('capture_generation')
                or run.get('capture_generation') != row.get('run_capture_generation')
                or end_guard(settings.root, run) != row['necessary_end_guard']):
            raise ValueError('target or required run changed')
        manifest = owned_regular(settings.root, settings.report.parent.relative_to(settings.root) / '.publication.json')
        with manifest.open('rb') as stream:
            raw = stream.read(1048577)
        if len(raw) > 1048576 or hashlib.sha256(raw).hexdigest() != row.get('publication_sha256'):
            raise ValueError('report generation changed')
        paths, absent = shutdown_dependency_paths(settings.root, manifest, json.loads(raw), snapshot['deliveries'])
        if (any(p.exists() or p.is_symlink() for p in absent)
                or policy_digest({k: identity(p) for k, p in paths.items()}) != row['shutdown_dependency_digest']):
            raise ValueError('delivery files changed')
        if identity(journal_path) != before:
            latest = journal.read_current()['evenings'][target]
            if (latest.get('last_necessary_run') != run
                    or capture_generation(latest, chosen) != run['capture_generation']):
                raise ValueError('target changed during shutdown probe')
        return {**view, 'shutdown_ready': True}
    except (OSError, KeyError, TypeError, ValueError, RecursionError):
        return {**view, 'shutdown_ready': False, 'reason': 'DELIVERY_DEPENDENCIES_CHANGED'}


def current_delivery(settings, day, target, now):
    try:
        row = read_summary(settings, day, target, now)
        return prerequisites(settings, day, target, now, row)
    except SummaryScopeError as exc:
        return {'shutdown_ready': False, 'reason': 'DELIVERY_EVIDENCE_UNAVAILABLE', 'pending_items': [str(exc)]}
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return {'shutdown_ready': False, 'reason': 'DELIVERY_EVIDENCE_UNAVAILABLE'}
