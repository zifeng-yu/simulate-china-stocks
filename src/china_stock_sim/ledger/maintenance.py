"""Explicit migration, append-only corrections, integrity checks and recoverable backups."""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import tomllib
from contextlib import closing
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from time import monotonic
from time import time as wall_time
from uuid import uuid4

from china_stock_sim.common import evidence_objects
from china_stock_sim.config import local_path
from china_stock_sim.ledger.backup_links import VerifiedLinkBatch, owned_regular, permitted
from china_stock_sim.ledger.backup_links import identity as link_identity
from china_stock_sim.ledger.backup_verification import Paused as BackupCreationPaused
from china_stock_sim.ledger.decision_evidence import (
    cached_validation,
    rebind_verified_dependencies,
    remember_validation,
    scope_link_chains,
    verification_scope,
)
from china_stock_sim.ledger.document_objects import document_layout, file_identity
from china_stock_sim.ledger.kernel import (
    EvidenceChanged,
    LedgerError,
    digest,
    ledger_lock,
    reject_credentials,
)
from china_stock_sim.ledger.schema import (
    SCHEMA_VERSION,
    check_schema,
    create_schema,
    create_strategy_schema,
    tables_for_version,
    validate_accounts,
)
from china_stock_sim.ledger.store import readonly_connection
from china_stock_sim.market.contracts import aware_time
from china_stock_sim.market.storage import write_json
from china_stock_sim.runtime.recording import stage

BACKUP_CONFIGS = ('default.toml', 'execution_rules.toml', 'tax_holding_rules.toml',
                  'preparation.toml')
BACKUP_VALIDATION_KIND = 'backup_archive_layout_v2'


def _config_files(root):
    """Only the ledger's non-secret operating configuration is portable."""
    files = []
    for name in BACKUP_CONFIGS:
        relative = f'configs/{name}'
        path = local_path(root, relative)
        if not path.is_file():
            if name == 'default.toml':
                raise ValueError('备份缺少必要的非密钥配置')
            continue
        raw = path.read_bytes()
        reject_credentials(tomllib.loads(raw.decode('utf-8')))
        files.append({'path': relative, 'sha256': hashlib.sha256(raw).hexdigest()})
    return files


def _strategy_integrity(root, db):
    """Validate all authoritative relationships without retaining every index body."""
    from china_stock_sim.ledger.backup_verification import strategy_integrity

    return strategy_integrity(root, db)


def file_hash(path):
    hasher = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            hasher.update(chunk)
    return hasher.hexdigest()


def backup_member_layout(evidence_root, item, *, verify=True):
    """Resolve one manifest member without changing its original restore semantics.

    A matching physical SHA always wins, including native CAS wrappers. Only an
    old data/plans member may instead be represented by a wrapper whose raw SHA
    is the manifest's original byte SHA. ``verify=False`` checks layout and file
    identities only; it is not proof that the compressed content is intact.
    """
    evidence_root = Path(evidence_root)
    relative, expected = item['path'], item['sha256']
    if (not isinstance(relative, str) or Path(relative).as_posix() != relative
            or not isinstance(expected, str) or not re.fullmatch(r'[0-9a-f]{64}', expected)):
        raise ValueError('备份成员路径或摘要无效')
    path = local_path(evidence_root, relative)
    current = evidence_root
    for part in Path(relative).parts:
        current = current / part
        if current.is_symlink():
            raise ValueError('备份成员路径不可含符号链接')
    before = file_identity(path)
    physical = _verified_backup_file(evidence_root, relative)['sha256']
    if file_identity(path) != before:
        raise EvidenceChanged(relative)
    result = {'path': relative, 'physical_sha256': physical, 'file_identity': before,
              'legacy_compressed': False, 'object_ref': None, 'storage_dependencies': []}
    if physical == expected:
        return result
    logical = item.get('content_hash')
    if (not relative.startswith('data/plans/') or Path(relative).suffix != '.json'
            or not isinstance(logical, str) or not re.fullmatch(r'[0-9a-f]{64}', logical)
            or Path(relative).stem != logical):
        raise ValueError('备份成员摘要不符且不允许压缩表示')
    layout = document_layout(evidence_root, relative, logical)
    wrapper = layout['wrapper']
    if (not wrapper or layout['physical_sha256'] != physical
            or layout['file_identity'] != before
            or wrapper['object_ref']['_evidence_ref']['sha256'] != expected):
        raise ValueError('旧备份压缩表示与原件身份不符')
    if verify:
        evidence_objects.verify(evidence_root, wrapper['object_ref'])
    for dependency in layout['storage_dependencies']:
        if file_identity(local_path(evidence_root, dependency['path'])) != dependency['file_identity']:
            raise EvidenceChanged(dependency['path'])
    if file_identity(path) != before:
        raise EvidenceChanged(relative)
    return {**result, 'legacy_compressed': True, 'object_ref': wrapper['object_ref'],
            'storage_dependencies': layout['storage_dependencies']}


def _backup_evidence_layouts(evidence_root, members):
    """Only verified legacy members may add storage-only CAS closure entries."""
    layouts, physical = {}, {}
    for item in members:
        relative = item['path']
        if relative in layouts:
            raise ValueError('备份证据清单重复')
        layout = backup_member_layout(evidence_root, item)
        layouts[relative] = layout
        candidates = [{'path': relative, 'sha256': layout['physical_sha256'],
                       'file_identity': layout['file_identity']}]
        candidates += layout['storage_dependencies']
        for dependency in candidates:
            previous = physical.get(dependency['path'])
            if previous and previous['sha256'] != dependency['sha256']:
                raise ValueError('备份压缩表示存在冲突依赖')
            physical[dependency['path']] = dependency
    return layouts, physical


def _references(value, paths, snapshots, observations, documents, objects=None, *, opaque=False):
    if isinstance(value, dict):
        if '_evidence_ref' in value:
            if objects is None or not evidence_objects.is_reference(value):
                raise ValueError('账本CAS引用格式不完整')
            metadata = value['_evidence_ref']
            previous = objects.get(metadata['path'])
            if previous and previous['reference'] != value:
                raise ValueError('同一CAS对象存在冲突引用')
            objects[metadata['path']] = {'reference': value,
                'expand': not opaque or bool(previous and previous['expand'])}
            return
        if isinstance(value.get('path'), str) and value['path'].startswith('data/plans/') and value.get('content_hash'):
            documents.setdefault(value['path'], set()).add(value['content_hash'])
        for key, item in value.items():
            if key == 'observation_ids' and isinstance(item, (list, tuple)):
                observations.update(x for x in item if isinstance(x, str))
            if key in {'market_snapshot_ids', 'strategy_market_snapshot_ids', 'snapshot_ids'} and isinstance(item, (list, tuple)):
                snapshots.update(x for x in item if isinstance(x, str))
            elif key in {'market_snapshot_id', 'snapshot_id'} and isinstance(item, str):
                snapshots.add(item)
            pdf = key == 'pdf' and evidence_objects.is_reference(item) and (
                item['_evidence_ref']['encoding'] == 'bytes+zlib'
                and item['_evidence_ref']['bytes'] <= 12 * 1024 * 1024)
            _references(item, paths, snapshots, observations, documents, objects,
                        opaque=pdf or key in {'original_record_ref', 'account_view_evidence'})
    elif isinstance(value, (list, tuple)):
        for item in value:
            _references(item, paths, snapshots, observations, documents, objects, opaque=opaque)
    elif isinstance(value, str) and value.startswith('data/plans/'):
        paths.add(value)


def _ledger_closure(root, db):
    """Collect complete evidence while releasing each expanded document promptly."""
    from china_stock_sim.ledger.backup_verification import ledger_closure

    return ledger_closure(root, db)


def _copy_evidence(root, destination_root, item, *, link_batch=None, verified_files=None):
    """Only immutable evidence can share an inode; database/configuration never use this path."""
    source = owned_regular(root, item['path'])
    before = link_identity(source)
    # Small files cost less to read than to open another proof. Share the
    # physical SHA of large originals; every destination still has its own check.
    shared_key = digest([item['path'], item['sha256']]) if before['stamp'][2] >= 1024 * 1024 else None
    reused = shared_key and cached_validation(root, 'archive_source_bytes', shared_key)
    if not reused:
        source_checksum = file_hash(source)
        if link_identity(source) != before:
            raise EvidenceChanged(item['path'])
        if source_checksum != item['sha256']:
            raise ValueError('备份证据摘要不符')
    # Check the archive root's ancestors before resolving a member within it.
    # Resolving the archive root first would hide an internal symlink replacement.
    archive_relative = str(Path(destination_root).relative_to(Path(root).resolve()))
    destination_root = owned_regular(root, archive_relative)
    destination = owned_regular(destination_root, item['path'])
    destination.parent.mkdir(parents=True, exist_ok=True)
    immutable = (item.get('kind') in {'evidence_object', 'source_object', 'market_snapshot'}
                 or item['path'].startswith('data/plans/'))
    linked = False
    if destination.exists():
        original = link_identity(destination)
        copy_checksum = file_hash(destination)
        if link_identity(owned_regular(destination_root, item['path'])) != original:
            raise EvidenceChanged(item['path'])
        if copy_checksum != item['sha256']:
            raise ValueError('已复制的备份证据摘要不符')
        linked = destination.samefile(source)
    elif immutable:
        try:
            os.link(source, destination)
            linked = True
        except OSError:
            pass
    if not linked and not destination.exists():
        fd, temporary = tempfile.mkstemp(prefix='.evidence-', dir=destination.parent)
        os.close(fd)
        try:
            shutil.copyfile(source, temporary)
            os.replace(temporary, destination)
        finally:
            Path(temporary).unlink(missing_ok=True)
    after = link_identity(source)
    destination_guard = link_identity(destination)
    changed_link = linked and before != after
    unchanged = permitted(before, after, 1) if changed_link else before == after
    if before['mode'] != after['mode'] or (linked and not destination.samefile(source)):
        raise ValueError('备份期间证据变化')
    if not unchanged:
        raise EvidenceChanged(item['path'])
    copy_checksum = file_hash(owned_regular(destination_root, item['path']))
    if (link_identity(owned_regular(root, item['path'])) != after
            or link_identity(owned_regular(destination_root, item['path'])) != destination_guard):
        raise EvidenceChanged(item['path'])
    if copy_checksum != item['sha256']:
        raise ValueError('备份期间证据变化，摘要不符')
    if shared_key and (not reused or changed_link):
        remember_validation(root, 'archive_source_bytes', shared_key, [{
            'path': item['path'], 'sha256': item['sha256'], 'file_identity': after['stamp']}])
    if changed_link and link_batch is not None:
        link_batch.linked(source, before, after, item['sha256'])
    if verified_files is not None:
        verified_files.append({'path': item['path'], 'sha256': item['sha256'],
                               'verified_guard': destination_guard})
    return 'HARDLINK' if linked else 'COPY'


def _backup_result(root, folder, manifest, manifest_sha256):
    evidence = manifest['evidence']
    incomplete = manifest['state'] != 'COMPLETE' or evidence['state'] != 'COMPLETE' or bool(evidence['issues'])
    return {'backup_id': manifest['backup_id'], 'read_only': True,
            'state': 'PARTIAL' if incomplete else 'READY', 'schema_version': manifest['schema_version'],
            'evidence_file_count': len(evidence['files']),
            'market_archive_required': bool(evidence['market_snapshots']),
            'manifest': str((folder / 'manifest.json').relative_to(root)),
            'manifest_sha256': manifest_sha256}


def _verified_backup_file(folder, relative, expected=None):
    path = owned_regular(folder, relative)
    before = file_identity(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        opened = os.fstat(stream.fileno())
        if [opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns] != before:
            raise EvidenceChanged(relative)
        checksum = hashlib.file_digest(stream, 'sha256').hexdigest()
    if file_identity(owned_regular(folder, relative)) != before:
        raise EvidenceChanged(relative)
    if expected is not None and checksum != expected:
        raise ValueError('备份文件摘要不符')
    return {'path': relative, 'sha256': checksum, 'file_identity': before}


def _remember_backup(root, folder, manifest, *, core_files, evidence_files, remember=True, rules=None):
    # Never bless the file's current stamp just because its bytes were verified
    # earlier. Every guard here must come from that actual read/hash operation.
    dependencies = [{**item, 'path': str((folder / item['path']).relative_to(root)),
                     'kind': 'backup_archive_file'} for item in core_files]
    dependencies += [{**item, 'path': str((folder / 'evidence' / item['path']).relative_to(root)),
                      'kind': 'backup_archive_file'} for item in evidence_files]
    for item in dependencies:
        if file_identity(owned_regular(root, item['path'])) != item['file_identity']:
            try:
                _verified_backup_file(root, item['path'], item['sha256'])
            except ValueError as exc:
                if isinstance(exc, EvidenceChanged):
                    raise
                raise ValueError('备份文件在核验后摘要不符') from exc
            raise EvidenceChanged(item['path'])
    if remember:
        remember_validation(root, BACKUP_VALIDATION_KIND, digest(manifest), dependencies,
                            **({'details': {'sealed_rules': rules}} if rules is not None else {}))


class MaintenanceMixin:
    def migrate(self):
        """Explicit schema upgrade; a failed transaction leaves the old ledger intact."""
        from china_stock_sim.ledger.account_policies import initialize_base_policy
        from china_stock_sim.ledger.store import initialize

        if not self.settings.database.exists():
            return initialize(self.settings, recorded_at=self._now().isoformat())
        with ledger_lock(self.root):
            with closing(readonly_connection(self.settings.database)) as db:
                version = check_schema(db, legacy=True)
                validate_accounts(db, self.settings)
            if version == SCHEMA_VERSION:
                return {'state': 'ALREADY_APPLIED', 'schema_version': SCHEMA_VERSION}
            if version == 3:
                raise LedgerError('LEDGER_COMPACTION_REQUIRED',
                    'schema3须先执行显式隔离压缩/核验切换；不可重新初始化base政策')
            backup = self._backup_locked('migration', legacy=True)
            if backup['state'] != 'COMPLETE':
                raise ValueError('迁移前备份证据不完整，拒绝升级账本')
            with closing(sqlite3.connect(self.settings.database, timeout=0)) as db:
                db.row_factory = sqlite3.Row
                db.execute('PRAGMA foreign_keys=ON')
                db.execute('BEGIN IMMEDIATE')
                try:
                    check_schema(db, legacy=True)
                    validate_accounts(db, self.settings)
                    if db.execute('PRAGMA user_version').fetchone()[0] != version:
                        raise ValueError('迁移期间账本结构已变化')
                    if version == 1:
                        create_schema(db, migrate=True, advance_version=False)
                    elif version == 2:
                        create_strategy_schema(db)
                    else:
                        raise ValueError('不支持的源账本版本')
                    recorded_at = self._now().isoformat()
                    accounts = [dict(row) for row in db.execute('SELECT * FROM accounts ORDER BY account_id')]
                    for account in accounts:
                        initialize_base_policy(db, root=self.root, settings=self.settings,
                                               account=account, recorded_at=recorded_at)
                    db.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
                    validate_accounts(db, self.settings)
                    check_schema(db)
                    db.commit()
                except Exception:
                    db.rollback()
                    raise
            return {'state': 'APPLIED', 'schema_version': SCHEMA_VERSION,
                    'backup_id': backup['backup_id'], 'accounts_preserved': True}

    def _evidence_inventory(self, db, *, legacy=False, progress=None):
        from china_stock_sim.ledger.backup_verification import ledger_closure, strategy_integrity

        # Share the same inode index across semantic checks and export batches.
        link_transitions = scope_link_chains(self.root)
        files, market = [], []
        if progress:
            from .backup_delta import prepare
            prepare(progress, db)
        issues = (strategy_integrity(self.root, db, unit=progress.unit) if progress
                  else _strategy_integrity(self.root, db))
        snapshots, observations = set(), set()
        try:
            closure = (ledger_closure(self.root, db, progress=progress) if progress
                       else _ledger_closure(self.root, db))
            files.extend(closure['files'])
            snapshots.update(closure['snapshots'])
            observations.update(closure['observations'])
        except (EvidenceChanged, BlockingIOError, InterruptedError, TimeoutError):
            raise
        except (ValueError, OSError) as exc:
            issues.append({'kind': 'MISSING_EVIDENCE_FILE',
                           'path': getattr(exc, 'details', {}).get('path'), 'reason': str(exc)})
            # Preserve independently known market diagnostics when a document is unavailable.
            version = db.execute('PRAGMA user_version').fetchone()[0]
            for table in tables_for_version(version):
                for row in db.execute(f'SELECT data FROM {table}'):
                    try:
                        _references(json.loads(row['data']), set(), snapshots, observations, {}, {})
                    except (ValueError, TypeError):
                        pass
        snapshots, observations = sorted(snapshots), sorted(observations)
        if progress:
            from . import backup_delta
            backup_delta.begin_exports(progress, self.market)
        snapshot_chunk, obs_chunk = (8, 1024) if progress else (1000, 100000)
        snapshot_batches = [snapshots[i:i+snapshot_chunk] for i in range(0, len(snapshots), snapshot_chunk)]
        observation_batches = (backup_delta.observation_batches(progress, observations, obs_chunk)
                               if progress and not snapshots else
                               [observations[i:i+obs_chunk] for i in range(0, len(observations), obs_chunk)])
        for index in range(max(len(snapshot_batches), len(observation_batches))):
            batch = snapshot_batches[index] if index < len(snapshot_batches) else []
            observed = observation_batches[index] if index < len(observation_batches) else []
            try:
                if self.market is None or not callable(getattr(self.market, 'evidence_manifest', None)):
                    raise ValueError('未提供公开数据证据导出接口')
                def export():
                    return self.market.evidence_manifest(batch, observation_ids=observed,
                                                         verified_transitions=link_transitions)
                exported = backup_delta.export(progress, self.market, batch, observed, export) if progress else export()
                if exported.get('state') != 'READY':
                    raise ValueError('市场证据清单未就绪')
                files.extend(exported['files'])
                market.append({'snapshot_ids': batch,
                               'observation_ids': exported['observation_ids'],
                               'index_required': exported['index_required'],
                               'verified': True, 'verification': 'public_evidence_manifest'})
            except (EvidenceChanged, BlockingIOError, InterruptedError, TimeoutError):
                raise
            except (ValueError, OSError, sqlite3.Error, KeyError) as exc:
                market.append({'snapshot_ids': batch, 'observation_ids': observed, 'verified': False})
                issues.append({'kind': 'MARKET_EVIDENCE_UNAVAILABLE',
                               'snapshot_ids': batch, 'reason': str(exc)})
        if progress:
            backup_delta.begin_exports(progress, self.market)
        return {'files': list({item['path']: item for item in files}.values()), 'market_snapshots': market, 'issues': issues,
                'state': 'COMPLETE' if not issues else 'PARTIAL',
                'market_archive_scope': 'Verified snapshot and recursive source files are copied; the mutable market index must be restored separately.'}

    def audit_status(self, account_id=None):
        try:
            with closing(readonly_connection(self.settings.database)) as db:
                db.execute('BEGIN')
                version = check_schema(db, legacy=True)
                validate_accounts(db, self.settings)
                evidence = self._evidence_inventory(db, legacy=version == 1)
                accounts = [dict(row) for row in db.execute('''
                    SELECT a.*, COALESCE(SUM(c.amount_fen),0) cash_fen,
                    SUM(CASE WHEN c.kind='INITIAL_CAPITAL' THEN 1 ELSE 0 END) opening_entries
                    FROM accounts a LEFT JOIN cash_entries c USING(account_id)
                    GROUP BY a.account_id ORDER BY a.account_id''')]
                if version >= 2:
                    states = {row['account_id']: json.loads(row['data'])
                              for row in db.execute('SELECT * FROM account_state')}
                    if set(states) != {row['account_id'] for row in accounts}:
                        raise ValueError('账户运行状态缺失')
                    for account in accounts:
                        account.update(states[account['account_id']])
                elif db.execute('SELECT COUNT(*) FROM cash_entries').fetchone()[0] != len(accounts):
                    raise ValueError('旧初始化账本包含未知流水')
                if account_id is not None:
                    accounts = [a for a in accounts if a['account_id'] == account_id]
                    if not accounts:
                        raise ValueError('未知账户')
                checks = []
                if version >= 2:
                    for row in db.execute('SELECT account_id,operation_id,result FROM operations'):
                        result = json.loads(row['result'])
                        if result.get('operation_id') != row['operation_id']:
                            checks.append({'kind': 'OPERATION_ID_MISMATCH', 'operation_id': row['operation_id']})
                    for row in db.execute('SELECT account_id,data FROM position_lots'):
                        lot = json.loads(row['data'])
                        for key in ('remaining_quantity', 'remaining_cost_fen', 'quantity', 'cost_fen'):
                            if key in lot and (type(lot[key]) is not int or lot[key] < 0):
                                checks.append({'kind': 'INVALID_LOT', 'account_id': row['account_id'], 'field': key})
                return {'state': 'INTEGRITY_ERROR' if checks else 'PARTIAL' if evidence['issues'] else 'READY',
                        'schema_version': version, 'accounts': accounts,
                        'evidence': evidence, 'issues': checks, 'read_only': True}
        except (ValueError, OSError, sqlite3.Error) as exc:
            return {'state': 'INTEGRITY_ERROR', 'reason': str(exc), 'read_only': True}

    def _backup_locked(self, label, *, legacy=False, captured=None, progress=None):
        if label not in {'daily', 'manual', 'migration'}:
            raise ValueError('备份类型必须是daily/manual/migration')
        identity = (captured['backup_id'] if captured else
                    f'{label}-{self._now().strftime("%Y%m%dT%H%M%S")}-{uuid4().hex[:12]}')
        folder = local_path(self.root, f'data/backups/ledger/{identity}')
        folder.mkdir(parents=True, exist_ok=bool(captured))
        destination = folder / 'ledger.sqlite3'
        from china_stock_sim.ledger.backup_checkpoint_links import PendingCheckpointLinks
        peers = PendingCheckpointLinks(self.root, identity)
        link_batch = VerifiedLinkBatch(self.root)
        manifest_path = owned_regular(folder, 'manifest.json')
        prior_manifest = manifest_path.exists()
        published_manifest = False
        rotating = False
        try:
            if captured and progress:
                progress.bind_capture_rows(destination)
                progress.database_stamp = file_identity(destination)
            with closing(readonly_connection(destination if captured else self.settings.database)) as source:
                source.execute('BEGIN')
                version = check_schema(source, legacy=legacy)
                validate_accounts(source, self.settings)
                evidence = stage('backup.evidence_inventory', lambda:
                                 self._evidence_inventory(source, legacy=version == 1, **({"progress": progress} if progress else {})))
                configuration = {'files': captured['configuration'] if captured else _config_files(self.root),
                                 'source': 'backup_time_non_secret_configuration'}
                if not captured:
                    stage('backup.sqlite_copy', lambda: self._copy_backup_database(source, destination))
                amounts = dict(source.execute('SELECT account_id,SUM(amount_fen) FROM cash_entries GROUP BY account_id'))
            storage = {'hardlinked_files': 0, 'copied_files': 0,
                       'database': 'SQLITE_BACKUP_INDEPENDENT', 'configuration': 'INDEPENDENT_COPY'}
            core_files = [_verified_backup_file(folder, 'ledger.sqlite3',
                           captured['database_sha256'] if captured else None)]
            copied_evidence = []
            def copy_members():
                for item in evidence['files']:
                    relative = item['path']
                    def copy_member():
                        checked = []
                        mode = _copy_evidence(self.root, folder / 'evidence', item,
                                              link_batch=link_batch, verified_files=checked)
                        guard = checked[0]['verified_guard']
                        return {'mode': mode, 'path': relative, 'sha256': item['sha256'],
                                'file_identity': guard['stamp']}
                    result = (progress.unit('copy:' + digest([relative, item['sha256']]), copy_member)
                              if progress else copy_member())
                    mode = result['mode']
                    guard = link_identity(owned_regular(folder / 'evidence', relative))
                    if guard['stamp'] != result['file_identity']:
                        raise EvidenceChanged(relative)
                    if progress:
                        progress.guard(folder / 'evidence', result)
                        # The verified hard link itself legitimately changes ctime of the live source.
                        if mode == 'HARDLINK' and relative in progress.data['guards']:
                            progress.data['guards'][relative] = guard['stamp']
                            closure = progress.data['closure'] or {}
                            source_info = closure.get('files', {}).get(relative)
                            if source_info and source_info['sha256'] == item['sha256']:
                                source_info['file_identity'] = guard['stamp']
                    copied_evidence.append({'path': relative, 'sha256': item['sha256'],
                                            'verified_guard': guard})
                    storage['hardlinked_files' if mode == 'HARDLINK' else 'copied_files'] += 1
            stage('backup.evidence_copy', copy_members)
            for item in configuration['files']:
                copied = folder / 'configuration' / item['path']
                if not captured:
                    copied.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(local_path(self.root, item['path']), copied)
                core_files.append(_verified_backup_file(folder,
                    'configuration/' + item['path'], item['sha256']))
            manifest = {'backup_id': identity, 'label': label,
                        'created_at': captured['created_at'] if captured else self._now().isoformat(),
                        'schema_version': version, 'database_sha256': core_files[0]['sha256'],
                        'balances_fen': amounts, 'evidence': evidence, 'configuration': configuration,
                        'storage': storage,
                        'state': 'COMPLETE' if not evidence['issues'] else 'PARTIAL'}
            if progress:
                progress.before('final')
                progress._check_guards()
            write_json(manifest_path, manifest)
            published_manifest = True
            expected_manifest = hashlib.sha256((json.dumps(manifest, ensure_ascii=False,
                indent=2, allow_nan=False) + '\n').encode()).hexdigest()
            core_files.append(_verified_backup_file(folder, 'manifest.json', expected_manifest))
            if label == 'daily' and not captured:
                candidates = sorted((p for p in folder.parent.glob('daily-*')
                                     if not p.name.startswith('daily-workflow-') and not p.is_symlink()
                                     and (p / 'manifest.json').is_file()
                                     and not (p / 'failure.json').exists()
                                     and json.loads((p / 'manifest.json').read_text()).get('state') == 'COMPLETE'),
                                    key=lambda p: (json.loads((p / 'manifest.json').read_text())['created_at'],
                                                   p.stat().st_mtime_ns), reverse=True)
                expired = candidates[30:]
                rotating = bool(expired)
                watched = peers.retention_anchors(copied_evidence) if rotating else None
                for old in expired:
                    if old != folder:
                        stage('backup.retention', lambda path=old: link_batch.remove_backup(path, file_hash, watched=watched))
            # One bounded cache pass after all links and retention unlinks. A
            # cache failure cannot invalidate the completed backup operation.
            try:
                from china_stock_sim.ledger import backup_link_journal
                backup_link_journal.append(self.root, link_batch)
                cache_result = rebind_verified_dependencies(self.root, link_batch.transitions(),
                    journal=backup_link_journal.load(self.root))
            except Exception:
                cache_result = {'state': 'CACHE_UNAVAILABLE'}
            verified_evidence = [{'path': item['path'], 'sha256': item['sha256'],
                'file_identity': link_batch.current_guard(
                    owned_regular(folder / 'evidence', item['path']),
                    item['verified_guard'], item['sha256'])['stamp']} for item in copied_evidence]
            stage('backup.proof', lambda: _remember_backup(
                self.root, folder, manifest, core_files=core_files, evidence_files=verified_evidence))
            if captured and (folder / 'failure.json').is_file():
                owned_regular(folder, 'failure.json').unlink()
            return {**manifest, 'validation_cache': cache_result,
                    'manifest': str((folder / 'manifest.json').relative_to(self.root))}
        except BackupCreationPaused:
            # Resuming a completed copy unit skips _copy_evidence. Preserve this
            # slice's verified links now, while holding the writer lock. Only
            # the sealing pass rebinds receipts against current source guards.
            if link_batch.records:
                try:
                    from china_stock_sim.ledger import backup_link_journal
                    backup_link_journal.append(self.root, link_batch)
                except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                    pass  # A missing hop forces ordinary cold verification.
            raise
        except (EvidenceChanged, BlockingIOError, InterruptedError, TimeoutError):
            if captured and published_manifest and not prior_manifest:
                # Only this call's uncommitted seal is withdrawn under the writer lock.
                # Capture, verified members and all earlier recovery points survive.
                owned_regular(folder, 'manifest.json').unlink(missing_ok=True)
            if not captured:
                write_json(folder / 'failure.json', {'backup_id': identity, 'state': 'FAILED',
                                                      'at': self._now().isoformat()})
            raise
        except Exception:
            # Keep previous successful backups untouched; this incomplete attempt is diagnostic only.
            write_json(folder / 'failure.json', {'backup_id': identity, 'state': 'FAILED',
                                                'at': self._now().isoformat()})
            raise

        finally:
            # A short slice can create links without reaching manifest publication.
            # A cache handoff never changes the writer's financial/archive outcome.
            try:
                peers.publish(link_batch)
                if rotating and not manifest_path.exists():
                    peers.update_writer(progress, link_batch)
            except (OSError, ValueError, RuntimeError, KeyError, TypeError, RecursionError):
                pass

    @staticmethod
    def _copy_backup_database(source, destination):
        with closing(sqlite3.connect(destination)) as copy:
            source.backup(copy)
            if copy.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError('备份库完整性检查失败')

    @staticmethod
    def _clone_workflow_database(db, source, destination):
        """Clone a pinned rollback-mode snapshot, never a live WAL or hard link."""
        import sys
        if (sys.platform != 'darwin' or not db.in_transaction
                or db.execute('PRAGMA journal_mode').fetchone()[0] != 'delete'
                or db.execute('PRAGMA database_list').fetchone()[2] != str(source)
                or source.is_symlink() or any(os.path.lexists(str(source) + suffix)
                                              for suffix in ('-wal', '-journal', '-shm'))):
            return False
        # The caller holds the ledger lock and SELECT has pinned the shared
        # SQLite lock. APFS separates the files on the first changed block.
        import ctypes
        clone = getattr(ctypes.CDLL(None), 'clonefile', None)
        if clone is None:
            return False
        clone.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int)
        clone.restype = ctypes.c_int
        before = file_identity(source)
        if clone(os.fsencode(source), os.fsencode(destination), 0):
            if os.path.lexists(destination):
                raise ValueError('备份克隆目标不完整')
            return False
        after = file_identity(destination)
        if (file_identity(source) != before or before[:2] == after[:2] or before[2] != after[2]):
            raise ValueError('备份克隆期间数据库身份变化')
        with closing(readonly_connection(destination)) as copied:
            if copied.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError('备份库完整性检查失败')
        return True

    def capture_workflow_backup(self, backup_id, versions):
        """Capture each workflow revision independently before deferring evidence work."""
        if not re.fullmatch(r'daily-workflow-[0-9a-f]{64}', backup_id):
            raise ValueError('无效的自动备份标识')
        folder = owned_regular(self.root, 'data/backups/ledger/' + backup_id)
        with ledger_lock(self.root):
            if folder.exists():
                try:
                    capture = self._workflow_backup_capture(folder)
                except (OSError, ValueError, KeyError, TypeError):
                    return {'state': 'INTEGRITY_ERROR', 'reason': 'CAPTURED_BACKUP_UNAVAILABLE'}
                if capture['versions'] != versions:
                    raise ValueError('自动备份修订身份不一致')
                return {'state': 'READY', 'backup_id': backup_id, 'created_at': capture['created_at']}
            folder.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='.capture-', dir=folder.parent) as temp:
                staging = Path(temp).resolve()
                config = _config_files(self.root)
                with closing(readonly_connection(self.settings.database)) as db:
                    db.execute('BEGIN')
                    check_schema(db)
                    observed = [[row['account_id'], json.loads(row['data'])['account_revision'],
                                 json.loads(row['data'])['report_revision']] for row in db.execute(
                                     'SELECT account_id,data FROM account_state ORDER BY account_id')]
                    if observed != versions:
                        return {'state': 'STALE_ACCOUNT', 'reason': 'BACKUP_REVISIONS_CHANGED'}
                    destination = staging / 'ledger.sqlite3'
                    if not self._clone_workflow_database(db, self.settings.database, destination):
                        self._copy_backup_database(db, destination)
                for item in config:
                    destination = staging / 'configuration' / item['path']
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(local_path(self.root, item['path']), destination)
                    _verified_backup_file(staging, 'configuration/' + item['path'], item['sha256'])
                capture = {'backup_id': backup_id, 'created_at': self._now().isoformat(),
                           'database_sha256': file_hash(staging / 'ledger.sqlite3'),
                           'configuration': config, 'versions': versions}
                write_json(staging / 'capture.json', capture)
                os.replace(staging, folder)
            return {'state': 'READY', 'backup_id': backup_id, 'created_at': capture['created_at']}

    def _workflow_backup_capture(self, folder):
        capture = json.loads(owned_regular(folder, 'capture.json').read_text())
        if capture['backup_id'] != folder.name or not isinstance(capture['configuration'], list):
            raise ValueError('自动备份取样身份不一致')
        aware_time(capture['created_at'])
        reject_credentials(capture)
        return capture

    def pending_workflow_backups(self):
        root = owned_regular(self.root, 'data/backups/ledger')
        rows = []
        previous = getattr(self, '_completed_workflow_manifests', {})
        current = {}
        for folder in root.glob('daily-workflow-*'):
            if not re.fullmatch(r'daily-workflow-[0-9a-f]{64}', folder.name) or folder.is_symlink():
                continue
            path = owned_regular(folder, 'manifest.json')
            failed = folder / 'failure.json'
            try:
                if not failed.exists():
                    identity = file_identity(path)
                    complete = previous.get(folder.name) == identity
                    if not complete:
                        complete = json.loads(path.read_text())['state'] == 'COMPLETE'
                    if complete and file_identity(path) == identity and not failed.exists():
                        if len(current) < 256:
                            current[folder.name] = identity
                        continue
            except (OSError, KeyError, ValueError, TypeError):
                pass
            try:
                captured = self._workflow_backup_capture(folder)
                rows.append({'backup_id': folder.name, 'created_at': captured['created_at'],
                             **({'previous_failure': True} if (folder / 'failure.json').exists() else {})})
            except (OSError, ValueError, KeyError, TypeError):
                rows.append({'backup_id': folder.name, 'created_at': '',
                             'reason': 'CAPTURED_BACKUP_UNAVAILABLE'})
        # This projection is used only to enumerate pending captures. Sealing,
        # verification and restore still validate the actual archive evidence.
        self._completed_workflow_manifests = current
        return sorted(rows, key=lambda row: (row['created_at'], row['backup_id']))

    def check_workflow_capture(self, backup_id, versions, *, allow_sealed=False):
        if not re.fullmatch(r'daily-workflow-[0-9a-f]{64}', backup_id):
            raise ValueError('无效的自动备份标识')
        folder = owned_regular(self.root, 'data/backups/ledger/' + backup_id)
        captured = self._workflow_backup_capture(folder)
        if captured['versions'] != versions or (folder/'failure.json').exists():
            return False
        manifest = owned_regular(folder, 'manifest.json')
        if manifest.exists():
            if not allow_sealed:
                return False
            sealed = json.loads(manifest.read_bytes())
            if (sealed.get('state') != 'COMPLETE' or sealed.get('backup_id') != backup_id
                    or sealed.get('database_sha256') != captured['database_sha256']
                    or sealed.get('configuration', {}).get('files') != captured['configuration']):
                return False
        _verified_backup_file(folder, 'ledger.sqlite3', captured['database_sha256'])
        for row in captured['configuration']:
            _verified_backup_file(folder, 'configuration/' + row['path'], row['sha256'])
        with closing(readonly_connection(folder/'ledger.sqlite3')) as db:
            check_schema(db)
            validate_accounts(db, self.settings)
            observed = []
            for row in db.execute('SELECT account_id,data FROM account_state ORDER BY account_id'):
                state = json.loads(row['data'])
                observed.append([row['account_id'], state['account_revision'], state['report_revision']])
            return observed == versions

    def finish_workflow_backup(self, backup_id, *, deadline=None):
        from china_stock_sim.ledger.backup_verification import (
            InvalidProgress,
            Progress,
            ProgressUnavailable,
            _retire_invalid_cursor,
        )

        if not re.fullmatch(r'daily-workflow-[0-9a-f]{64}', backup_id):
            raise ValueError('无效的自动备份标识')
        started, wall_started = monotonic(), wall_time()
        with ledger_lock(self.root), verification_scope(self.root, persist=True):
            folder = owned_regular(self.root, 'data/backups/ledger/' + backup_id)
            try:
                capture = self._workflow_backup_capture(folder)
                relative = str((folder / 'ledger.sqlite3').relative_to(self.root))
                key = digest([relative, capture['database_sha256']])
                if not cached_validation(self.root, 'archive_captured_database', key):
                    info = _verified_backup_file(folder, 'ledger.sqlite3', capture['database_sha256'])
                    remember_validation(self.root, 'archive_captured_database', key, [{**info, 'path': relative}])
            except (EvidenceChanged, BlockingIOError, InterruptedError, TimeoutError):
                return {'state': 'WAITING', 'backup_id': backup_id, 'reason': 'BACKUP_CAPTURE_RECHECK'}
            except (OSError, ValueError, KeyError, TypeError):
                return {'state': 'INTEGRITY_ERROR', 'backup_id': backup_id,
                        'reason': 'CAPTURED_BACKUP_UNAVAILABLE'}
            if deadline is None:
                return self._backup_locked('daily', captured=capture)
            from china_stock_sim.ledger.archive_rules import creation_rules
            name = 'create-' + backup_id
            if monotonic() >= deadline:
                return {'state': 'WAITING', 'backup_id': backup_id, 'reason': 'BACKUP_CAPTURED_PENDING'}
            progress = None
            try:
                progress = Progress(self.root, name, deadline, {'capture': digest(capture),
                                    'rules': creation_rules(), 'archive': backup_id}, started, wall_started)
                try:
                    result = self._backup_locked('daily', captured=capture, progress=progress)
                except BackupCreationPaused:
                    progress.save()
                    return {'state': 'WAITING', 'backup_id': backup_id, 'reason': 'BACKUP_ARCHIVE_IN_PROGRESS',
                            'verification_phase': progress.phase, 'verification_progress': progress.summary()}
                if result.get('state') == 'COMPLETE':
                    from .backup_delta import publish
                    with closing(readonly_connection(folder / 'ledger.sqlite3')) as db:
                        db.execute('BEGIN')
                        publish(progress, db)
                    result = {**result, 'verification_phase': 'complete',
                              'verification_progress': progress.summary()}
                progress.clear()
                return result
            except EvidenceChanged as exc:
                if progress is not None:
                    try:
                        return {**progress.wait_for_stable_evidence(exc), 'backup_id': backup_id}
                    except (EvidenceChanged, ProgressUnavailable, OSError):
                        pass
                return {'state': 'WAITING', 'backup_id': backup_id, 'reason': 'BACKUP_EVIDENCE_CHANGED',
                        'verification_progress': exc.details}
            except (BlockingIOError, InterruptedError, TimeoutError):
                return {'state': 'WAITING', 'backup_id': backup_id, 'reason': 'BACKUP_IO_PENDING'}
            except InvalidProgress as exc:
                if progress is None:
                    _retire_invalid_cursor(self.root, name, exc)
                else:
                    progress.clear()
                return {'state': 'WAITING', 'backup_id': backup_id, 'reason': 'BACKUP_CREATION_RECHECK'}

    def backup(self, *, label='daily'):
        with ledger_lock(self.root), verification_scope(self.root, persist=True):
            return self._backup_locked(label)

    def verify_backup(self, backup_id):
        with verification_scope(self.root, persist=False):
            return self._verify_backup(backup_id)

    def _verify_backup(self, backup_id):
        from china_stock_sim.ledger.backup_verification import verify_archive

        return verify_archive(self, backup_id)

    def verify_backup_step(self, backup_id, *, budget_seconds):
        """Explicit bounded maintenance; only derived progress/proofs may be written."""
        from china_stock_sim.ledger.backup_verification import verify_archive_step

        return verify_archive_step(self, backup_id, budget_seconds=budget_seconds)

    def weekly_backup_check(self, backup_id, *, week, budget_seconds, protected=(), verified=None):
        from .backup_weekly import drill
        return drill(self, backup_id, week, budget_seconds, protected, verified or {})

    def restore_backup(self, backup_id, target_root, *, deadline=None, wall_deadline=None):
        """Restore only into a new isolated directory; never overwrite a running ledger."""
        if not isinstance(backup_id, str) or Path(backup_id).name != backup_id:
            raise ValueError('备份ID无效')
        if deadline is not None and wall_deadline is None:
            wall_deadline = wall_time() + max(0, deadline - monotonic())

        def check_budget():
            if ((deadline is not None and monotonic() >= deadline)
                    or (wall_deadline is not None and wall_time() >= wall_deadline)):
                raise TimeoutError('恢复演练到达调度边界')

        def members(items):
            for item in items:
                check_budget()
                yield item

        check_budget()
        folder = local_path(self.root, f'data/backups/ledger/{backup_id}')
        verification = self.verify_backup(backup_id)
        if verification['state'] not in {'READY', 'PARTIAL'}:
            raise ValueError('备份摘要、配置或引用完整性核验失败')
        from china_stock_sim.common.validator_sources import require_current
        from china_stock_sim.ledger.backup_verification import _archive_flags, _archive_header

        folder, manifest, header = _archive_header(self, backup_id)
        if verification['manifest_sha256'] != header['sha256']:
            raise EvidenceChanged('manifest.json')
        source = owned_regular(folder, 'ledger.sqlite3')
        database_guard = file_identity(source)
        if manifest['backup_id'] != backup_id or file_hash(source) != manifest['database_sha256']:
            raise ValueError('备份摘要不符')
        target = Path(target_root).resolve()
        if target == self.root or target == Path(__file__).resolve().parents[3]:
            raise ValueError('只能恢复到隔离目录')
        if target.exists() and any(target.iterdir()):
            raise ValueError('恢复目标必须为空隔离目录')
        with closing(readonly_connection(source)) as db:
            version = check_schema(db, legacy=True)
            if version != manifest['schema_version']:
                raise ValueError('备份结构版本与清单不符')
            validate_accounts(db, self.settings)
        configuration = manifest.get('configuration', {}).get('files')
        if not isinstance(configuration, list) or not configuration:
            raise ValueError('备份缺少自身配置，拒绝使用当前配置恢复')
        allowed = {f'configs/{name}' for name in BACKUP_CONFIGS}
        seen, default = set(), None
        for item in members(configuration):
            relative = item.get('path')
            if relative not in allowed or relative in seen:
                raise ValueError('备份配置清单包含未知或重复路径')
            seen.add(relative)
            copied = local_path(folder / 'configuration', relative)
            if file_hash(copied) != item.get('sha256'):
                raise ValueError('备份配置摘要不符')
            parsed = tomllib.loads(copied.read_text(encoding='utf-8'))
            reject_credentials(parsed)
            if relative == 'configs/default.toml':
                default = parsed
        if default is None:
            raise ValueError('备份缺少必要的非密钥配置')
        database = local_path(target, default['paths']['database'])
        if not database.is_relative_to(target / 'data/state'):
            raise ValueError('备份账本路径必须保存于data/state下')
        # Verify every copied evidence byte before creating the recovery tree.
        layouts, _ = _backup_evidence_layouts(folder / 'evidence', members(manifest['evidence']['files']))
        # A PARTIAL creation proof can include recorded index failures. Only
        # READY certifies strategy indexes for this exact authenticated manifest.
        if verification['state'] == 'PARTIAL':
            with closing(readonly_connection(source)) as db:
                if _strategy_integrity(folder / 'evidence', db):
                    raise ValueError('备份政策或决策索引与原件不一致')
        # Each restored member is also checked against its original SHA.
        # Keep the source database and sidecars bound across SQLite's copy.
        _archive_flags(folder)
        if database_guard != file_identity(source):
            raise EvidenceChanged('ledger.sqlite3')
        check_budget()
        target.mkdir(parents=True, exist_ok=True)
        database.parent.mkdir(parents=True)
        with closing(readonly_connection(source)) as db, closing(sqlite3.connect(database)) as dest:
            db.backup(dest)
        _archive_flags(folder)
        if database_guard != file_identity(source):
            raise EvidenceChanged('ledger.sqlite3')
        with closing(readonly_connection(database)) as verified:
            check_schema(verified, legacy=True)
            validate_accounts(verified, self.settings)
            balances = dict(verified.execute('SELECT account_id,SUM(amount_fen) FROM cash_entries GROUP BY account_id'))
            if balances != manifest['balances_fen']:
                raise ValueError('恢复后的账户余额与备份不符')
        for item in members(manifest['evidence']['files']):
            dest = local_path(target, item['path'])
            dest.parent.mkdir(parents=True, exist_ok=True)
            layout = layouts[item['path']]
            if layout['legacy_compressed']:
                with dest.open('wb') as stream:
                    for chunk in evidence_objects.iter_bytes(folder / 'evidence', layout['object_ref']):
                        stream.write(chunk)
            else:
                shutil.copyfile(folder / 'evidence' / item['path'], dest)
            if file_hash(dest) != item['sha256']:
                raise ValueError('恢复后的证据文件摘要不符')
        for item in members(configuration):
            dest = local_path(target, item['path'])
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(folder / 'configuration' / item['path'], dest)
            if file_hash(dest) != item['sha256']:
                raise ValueError('恢复后的配置摘要不符')
        _archive_flags(folder)
        if (file_identity(source) != database_guard or
                file_identity(owned_regular(folder, 'manifest.json')) != header['file_identity']):
            raise EvidenceChanged('restore source')
        require_current()
        missing_market = bool(manifest['evidence']['market_snapshots'])
        receipt = {'state': 'RESTORED_AUDIT_PARTIAL' if missing_market or manifest['evidence']['issues'] else 'RESTORED',
                   'backup_id': backup_id, 'restored_at': self._now().isoformat(),
                   'target': str(target), 'market_archive_required': missing_market,
                   'reason': '市场原件须由数据层独立恢复和核验' if missing_market else None}
        write_json(target / 'data/state/restore-receipt.json', receipt)
        return receipt

    def _correct_fee_cost(self, tx, reference, correction, delta):
        """Bounded FIFO cost adjustment for a plain buy lot, preserving all original fills."""
        identity, day = correction['correction_id'], correction['effective_date']
        fill = tx.get('fills', reference['reference_id'])
        if fill is None or reference['kind'] not in {'COMMISSION_FEN', 'STAMP_FEN', 'TRANSFER_FEN'}:
            raise LedgerError('CONFLICT', '费用更正必须关联已确认成交的费用分项')
        if correction['new_amount_fen'] > 0:
            raise LedgerError('INVALID_INPUT', '调整后交易费用不能为正现金收入')
        metadata = {'pnl_adjustment_fen': 0, 'transaction_fee_adjustment_fen': -delta}
        if fill['side'] == 'SELL':
            return {**metadata, 'realized_pnl_adjustment_fen': delta}
        lot_id = f'buy:{fill["order_id"]}'
        lot = tx.get('position_lots', lot_id)
        if lot is None:
            raise LedgerError('CONFLICT', '买入费用没有可核查原批次')
        movements = tx.list('lot_movements', lot_id=lot_id)
        allowed = {'BUY', 'SELL', 'FEE_COST_ADJUSTMENT', 'FEE_SALE_COST_ADJUSTMENT'}
        if any(m.get('kind') not in allowed for m in movements):
            raise LedgerError('CONFLICT', '批次涉及送转或复杂成本链，费用更正须维护核查')
        buys = [m for m in movements if m['kind'] == 'BUY']
        if len(buys) != 1:
            raise LedgerError('CONFLICT', '原买入批次不唯一')
        acquired = buys[0]['effective_date']
        if day != acquired:
            raise LedgerError('CONFLICT', '费用更正有效日必须对应原买入日')
        initial_quantity = buys[0]['quantity_delta']
        basis = buys[0]['cost_delta_fen'] + sum(m['cost_delta_fen'] for m in movements
                                               if m['kind'] == 'FEE_COST_ADJUSTMENT')
        new_basis = basis - delta
        if new_basis < 0:
            raise LedgerError('CONFLICT', '费用更正导致批次成本为负')
        old_remaining, new_remaining, quantity = basis, new_basis, initial_quantity
        allocations = []
        sells = sorted((m for m in movements if m['kind'] == 'SELL'),
                       key=lambda m: (m['effective_date'], movements.index(m)))
        for movement in sells:
            sold = -movement['quantity_delta']
            if sold <= 0 or sold > quantity:
                raise LedgerError('CONFLICT', '历史FIFO消耗数量矛盾')
            old_cost = old_remaining if sold == quantity else int((Decimal(old_remaining) * sold / quantity).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
            new_cost = new_remaining if sold == quantity else int((Decimal(new_remaining) * sold / quantity).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
            allocations.append((movement, new_cost - old_cost))
            old_remaining -= old_cost
            new_remaining -= new_cost
            quantity -= sold
        if quantity != lot['quantity'] or old_remaining != lot['cost_fen']:
            raise LedgerError('CONFLICT', '当前批次成本与历史FIFO不一致')
        lot['cost_fen'] = new_remaining
        tx.save('position_lots', lot_id, lot)
        movement_id = f'fee-cost:{digest([tx.account_id, identity])}'
        tx.append('lot_movements', movement_id, {
            'movement_id': movement_id, 'lot_id': lot_id, 'code': lot['code'],
            'effective_date': acquired, 'quantity_delta': 0, 'cost_delta_fen': -delta,
            'kind': 'FEE_COST_ADJUSTMENT', 'reference_id': identity})
        for movement, cost_change in allocations:
            if not cost_change:
                continue
            part_id = f'fifo:{digest([identity, movement["id"]])}'
            tx.append('lot_movements', f'fee-sale:{part_id}', {
                'movement_id': f'fee-sale:{part_id}', 'lot_id': lot_id, 'code': lot['code'],
                'effective_date': movement['effective_date'], 'quantity_delta': 0,
                'cost_delta_fen': -cost_change, 'kind': 'FEE_SALE_COST_ADJUSTMENT',
                'reference_id': identity})
            tx.append('corrections', part_id, {
                'correction_id': part_id, 'parent_correction_id': identity,
                'kind': 'FIFO_FEE_COST', 'effective_date': movement['effective_date'],
                'realized_cost_adjustment_fen': -cost_change, 'pnl_adjustment_fen': 0,
                'delta_fen': 0, 'reason': correction['reason'], 'processed_at': tx.now,
                'lot_id': lot_id, 'reference_id': movement['reference_id']})
        return {**metadata, 'lot_id': lot_id, 'remaining_cost_adjustment_fen': new_remaining-old_remaining}

    def apply_correction(self, account_id, correction, *, operation_id, expected_revision):
        """Apply a bounded confirmed amount/fee difference, never replay a past trade."""
        day = correction.get('effective_date')

        def apply(tx):
            identity = correction.get('correction_id')
            kind = correction.get('kind')
            if kind not in {'CASH_ADJUSTMENT', 'FEE_ADJUSTMENT'}:
                raise LedgerError('CONFLICT', '该更正需要维护核查，不自动更改股份或成交成立性')
            if not identity or not correction.get('reason') or not correction.get('reference_id'):
                raise LedgerError('INVALID_INPUT', '更正须含身份、原因和原记录关联')
            old = tx.get('corrections', identity)
            if old:
                raise LedgerError('CONFLICT', '更正ID已经处理')
            reference = tx.get('cash_entries', correction['reference_id'])
            if reference is None:
                raise LedgerError('INVALID_INPUT', '更正关联的原现金流水不存在')
            before, after = correction.get('old_amount_fen'), correction.get('new_amount_fen')
            revised_amount = reference['amount_fen'] + sum(
                item.get('delta_fen', 0) for item in tx.list('corrections')
                if item.get('reference_id') == correction['reference_id'])
            if type(before) is not int or type(after) is not int or revised_amount != before:
                raise LedgerError('CONFLICT', '更正原值不匹配或已有更正')
            if reference['kind'] == 'INITIAL_CAPITAL':
                raise LedgerError('CONFLICT', '不能通过更正改变初始本金')
            delta = after - before
            if reference.get('effective_date') != day or day > self._now().astimezone(self.settings.timezone).date().isoformat():
                raise LedgerError('INVALID_INPUT', '更正须使用原流水有效日且不能提前入账')
            if kind == 'CASH_ADJUSTMENT' and reference['kind'] in {'BUY', 'SELL', 'COMMISSION_FEN', 'STAMP_FEN', 'TRANSFER_FEN'}:
                raise LedgerError('CONFLICT', '成交本金不可自动更改，费用须使用费用更正')
            for plan in tx.list('plans'):
                target = plan.get('target_session', '')
                orders = tx.list('orders', plan_id=plan.get('plan_id', plan['id']))
                pending = any(order.get('status') not in {'FILLED', 'NOT_FILLED'} for order in orders)
                unresolved_plan = not orders and plan.get('status', plan.get('state')) != 'EMPTY'
                if (target >= day and (pending or unresolved_plan)) or (target > day and delta < 0):
                    raise LedgerError('CONFLICT', '更正影响后续或未完成冻结计划，须维护核查')
            self._verify_evidence(correction, required=True)
            if not delta:
                raise LedgerError('INVALID_INPUT', '更正没有金额差异')
            if tx.balance() + delta < 0:
                raise LedgerError('CONFLICT', '更正会造成负现金')
            cost_adjustment = self._correct_fee_cost(tx, reference, correction, delta) if kind == 'FEE_ADJUSTMENT' else {}
            tx.cash(f'correction:{digest([account_id, identity])}', kind, delta, day,
                    correction['reference_id'], {'correction_id': identity, 'reason': correction['reason']})
            record = {**correction, 'delta_fen': delta, 'processed_at': tx.now,
                      'affected_from': day, 'status': 'APPLIED', **cost_adjustment}
            tx.append('corrections', identity, record)
            # Flag affected published statements for an explicit new revision, retaining originals.
            for statement in tx.list('daily_nav'):
                if statement.get('session', statement.get('target_session', '')) >= day:
                    tx.save('job_runs', f'correction:{identity}:{statement["id"]}', {
                        'kind': 'RESTATE_SESSION', 'session': statement.get('session', statement.get('target_session')),
                        'state': 'PENDING', 'correction_id': identity, 'reason': correction['reason']})
            affected = [statement.get('session', statement.get('target_session'))
                        for statement in tx.list('daily_nav')
                        if statement.get('session', statement.get('target_session', '')) >= day]
            if affected:
                tx.state['restate_from'] = min(tx.state.get('restate_from') or day, day)
                tx.state['restate_through'] = max(tx.state.get('restate_through') or day, *affected)
            prior = tx.state.get('settled_through')
            if prior and prior >= day:
                previous = self.market.calendar_operation('previous_session', day) if self.market else None
                tx.state['settled_through'] = previous.data if previous and previous.ready else None
                tx.state['valued_through'] = tx.state['settled_through']
            return {'state': 'APPLIED', 'correction_id': identity, 'delta_fen': delta,
                    'requires_statement_revision': True}

        return self._mutate(account_id, operation_id, correction, expected_revision, day, apply)
