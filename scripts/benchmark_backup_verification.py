"""Offline backup proof/closure benchmark, always in an owned temporary fixture.

Setup and each timed pass use separate processes. No production backup, workflow,
collector, model, installed task or production database is opened. Python read
bytes are instrumented application reads, not SQLite/OS physical I/O. RSS is the
fresh worker process lifetime maximum; it is never summed across workers.
"""

import argparse
import builtins
import hashlib
import io
import json
import os
import resource
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter

REPOSITORY = Path(__file__).resolve().parents[1]
MARKER = '.backup-verification-benchmark.json'
NOW = '2026-11-13T12:00:00+08:00'
CONFIGS = ('default.toml', 'execution_rules.toml', 'tax_holding_rules.toml', 'preparation.toml')


def digest(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()
    return hashlib.sha256(raw).hexdigest()


def file_hash(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def no_network():
    def denied(*args, **kwargs):
        raise AssertionError('Offline benchmark cannot use network or DNS')
    socket.socket.connect = denied
    socket.socket.connect_ex = denied
    socket.create_connection = denied
    socket.getaddrinfo = denied


def owned(root):
    root = root.resolve()
    temporary = Path(tempfile.gettempdir()).resolve()
    if root == REPOSITORY or not root.is_relative_to(temporary):
        raise ValueError('Benchmark root must be under the system temporary directory')
    if root.is_symlink() or not (root / MARKER).is_file():
        raise ValueError('Missing benchmark-owned fixture marker')
    value = json.loads((root / MARKER).read_text())
    if value.get('format') != 1 or value.get('purpose') != 'offline-backup-benchmark':
        raise ValueError('Invalid fixture marker')
    return root


def load_book(args):
    source = Path(args.source).resolve()
    sys.path.insert(0, str(source))
    import china_stock_sim
    from china_stock_sim.config import load_settings
    from china_stock_sim.ledger import LedgerService
    if not Path(china_stock_sim.__file__).resolve().is_relative_to(source):
        raise AssertionError('Selected source was not imported')
    no_network()
    root = owned(Path(args.root))
    return LedgerService(load_settings(root), clock=lambda: datetime.fromisoformat(NOW), test_mode=True)


def table_summary(database):
    with sqlite3.connect(f'file:{database}?mode=ro', uri=True) as db:
        db.execute('PRAGMA query_only=ON')
        names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {'tables': {name: db.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
                           for name in names},
                'balances_fen': dict(db.execute('SELECT account_id,sum(amount_fen) FROM cash_entries GROUP BY account_id'))}


def file_inventory(root):
    """Metadata only; derived bytes and count do not claim APFS exclusive use."""
    rows = []
    if root.exists():
        for parent, dirs, files in os.walk(root, followlinks=False):
            dirs[:] = [d for d in dirs if not (Path(parent) / d).is_symlink()]
            for name in files:
                path = Path(parent) / name
                if path.is_symlink():
                    raise ValueError('Unexpected benchmark symlink')
                info = path.stat()
                rows.append((str(path.relative_to(root)), info.st_size, info.st_mtime_ns))
    return {'files': len(rows), 'logical_bytes': sum(r[1] for r in rows),
            'metadata_sha256': digest(rows)}


def immutable_binding(root, backup_id):
    folder = root / 'data/backups/ledger' / backup_id
    manifest = json.loads((folder / 'manifest.json').read_text())
    closure = {}
    for item in manifest['evidence']['files']:
        for row in [item, *item.get('storage_dependencies', [])]:
            if row['path'] in closure and closure[row['path']] != row['sha256']:
                raise AssertionError('Conflicting fixture closure')
            closure[row['path']] = row['sha256']
    return {'closure_files': len(closure), 'closure_path_sha256_set': digest(sorted(closure.items())),
            'database_sha256': manifest['database_sha256'],
            'accounts': table_summary(folder / 'ledger.sqlite3'),
            'evidence_state': manifest['evidence']['state'], 'backup_state': manifest['state'],
            'configuration': {r['path']: r['sha256'] for r in manifest['configuration']['files']},
            'proof_dependencies': len(closure) + 2 + len(manifest['configuration']['files'])}


def derived_inventory(root, backup_id):
    from china_stock_sim.ledger import decision_evidence, maintenance
    from china_stock_sim.ledger.kernel import digest as ledger_digest
    manifest = json.loads((root / 'data/backups/ledger' / backup_id / 'manifest.json').read_text())
    key = decision_evidence._validation_key(root, maintenance.BACKUP_VALIDATION_KIND, ledger_digest(manifest))
    directory = root / 'data/state/verification'
    receipt = directory / (key + '.json')
    return {'all_verification': file_inventory(directory),
            'target_root_receipt_bytes': receipt.stat().st_size if receipt.is_file() else 0,
            'target_segments': file_inventory(directory / 'backup-segments' / key)}


def fixture(args):
    book = load_book(args)
    from china_stock_sim.common import evidence_objects
    from china_stock_sim.ledger import maintenance
    from china_stock_sim.ledger.evidence import document
    from china_stock_sim.ledger.kernel import canonical
    from china_stock_sim.ledger.store import readonly_connection
    book.initialize()
    references = []
    for index in range(args.documents):
        token = hashlib.sha256(f'offline-history:{index}'.encode()).hexdigest()
        payload = (token * ((args.document_bytes + 63) // 64))[:args.document_bytes]
        body = {'fixture': 'immutable-history', 'ordinal': index, 'payload': payload}
        if references and index % 8:
            body['prior_document'] = references[-1]
        references.append(document(book.root, 'benchmark-history', body))
    with sqlite3.connect(book.settings.database) as db:
        for index, reference in enumerate(references):
            db.execute('INSERT INTO job_runs VALUES(?,?,?)',
                       (f'benchmark-document:{index}', 'S1', canonical({'document': reference})))
    with readonly_connection(book.settings.database) as db:
        initial = maintenance._ledger_closure(book.root, db)
    existing = len({r['path'] for r in initial['files']})
    # Four independent configs, one manifest and one consistent DB are core files.
    remaining = max(0, args.dependencies - existing - 6)
    small = [evidence_objects.put_json(book.root, {'fixture': 'unique-CAS-leaf', 'ordinal': index})
             for index in range(remaining)]
    with sqlite3.connect(book.settings.database) as db:
        for index in range(0, len(small), 64):
            db.execute('INSERT INTO job_runs VALUES(?,?,?)',
                       (f'benchmark-leaves:{index}', 'S1', canonical({'references': small[index:index + 64]})))
    before = table_summary(book.settings.database)
    saved = book.backup(label='manual')
    if saved['state'] != 'COMPLETE':
        raise AssertionError(('Fixture backup incomplete', saved['state']))
    assert table_summary(book.settings.database) == before
    binding = immutable_binding(book.root, saved['backup_id'])
    assert binding['proof_dependencies'] >= args.dependencies
    meta = {'format': 1, 'purpose': 'offline-backup-benchmark', 'backup_id': saved['backup_id'],
            'shape': {'documents': args.documents, 'document_payload_bytes': args.document_bytes,
                      'requested_dependencies': args.dependencies, 'CAS_leaf_objects': remaining},
            'binding': binding}
    (book.root / MARKER).write_text(json.dumps(meta, sort_keys=True) + '\n')
    return {'state': 'FIXTURE_READY', **meta, 'derived': derived_inventory(book.root, saved['backup_id'])}


class CountedFile:
    def __init__(self, stream, counts):
        self.stream, self.counts = stream, counts

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def __enter__(self):
        self.stream.__enter__()
        return self

    def __exit__(self, *args):
        return self.stream.__exit__(*args)

    def _read(self, value):
        self.counts['python_read_calls'] += 1
        self.counts['python_read_bytes'] += len(value.encode('utf-8')) if isinstance(value, str) else len(value)
        return value

    def read(self, *args):
        return self._read(self.stream.read(*args))

    def readline(self, *args):
        return self._read(self.stream.readline(*args))

    def readinto(self, target):
        size = self.stream.readinto(target)
        self.counts['python_read_calls'] += 1
        self.counts['python_read_bytes'] += size or 0
        return size

    def __iter__(self):
        return self

    def __next__(self):
        return self._read(next(self.stream))

    def write(self, value):
        size = self.stream.write(value)
        self.counts['python_write_calls'] += 1
        self.counts['python_write_bytes'] += len(value.encode('utf-8')) if isinstance(value, str) else len(value)
        return size


@contextmanager
def count_io(root):
    counts = {k: 0 for k in ('python_read_calls', 'python_read_bytes', 'python_write_calls', 'python_write_bytes')}
    originals = (builtins.open, io.open, os.open, os.fdopen)
    descriptors = {}

    def belongs(file):
        if isinstance(file, (str, bytes, os.PathLike)):
            try:
                return Path(os.fsdecode(file)).absolute().is_relative_to(root)
            except (ValueError, TypeError):
                pass
        return False

    def wrap(original):
        def opened(file, *args, **kwargs):
            result = original(file, *args, **kwargs)
            if belongs(file):
                return CountedFile(result, counts)
            return result
        return opened

    def descriptor_open(file, *args, **kwargs):
        descriptor = originals[2](file, *args, **kwargs)
        descriptors[descriptor] = belongs(file)
        return descriptor

    def descriptor_stream(descriptor, *args, **kwargs):
        result = originals[3](descriptor, *args, **kwargs)
        return CountedFile(result, counts) if descriptors.get(descriptor) else result

    builtins.open, io.open = wrap(originals[0]), wrap(originals[1])
    os.open, os.fdopen = descriptor_open, descriptor_stream
    try:
        yield counts
    finally:
        builtins.open, io.open, os.open, os.fdopen = originals


def contract_result(result):
    return {key: result.get(key) for key in ('state', 'read_only', 'schema_version',
            'evidence_file_count', 'market_archive_required') if key in result}


def measure(args):
    book = load_book(args)
    from china_stock_sim.ledger import decision_evidence
    meta = json.loads((book.root / MARKER).read_text())
    backup_id = meta['backup_id']
    before_db = file_hash(book.settings.database)
    before_derived = derived_inventory(book.root, backup_id)
    hidden = book.root / '.verification-hidden-for-cold-read'
    verification = book.root / 'data/state/verification'
    if args.phase == 'cold' and verification.exists():
        if hidden.exists():
            raise ValueError('A prior cold pass did not restore its derived directory')
        verification.rename(hidden)
    before_usage = resource.getrusage(resource.RUSAGE_SELF)
    started = perf_counter()
    try:
        with count_io(book.root) as counts, decision_evidence.verification_scope(book.root, persist=False) as metrics:
            if args.phase == 'rebind':
                book.clock = lambda: datetime.fromisoformat(NOW) + timedelta(minutes=args.round)
                result = book.backup(label='manual')
            elif args.phase == 'step':
                method = getattr(book, 'verify_backup_step', None)
                if method is None:
                    raise ValueError('Selected source has no explicit resumable verification API')
                result = method(backup_id, budget_seconds=args.budget_seconds)
            else:
                result = book.verify_backup(backup_id)
        elapsed = perf_counter() - started
        usage = resource.getrusage(resource.RUSAGE_SELF)
    finally:
        if hidden.exists():
            if verification.exists():
                raise AssertionError('Read-only cold verification wrote a derived directory')
            hidden.rename(verification)
    if file_hash(book.settings.database) != before_db:
        raise AssertionError('Benchmark verification/backup changed the live fixture ledger')
    after_derived = derived_inventory(book.root, backup_id)
    if args.phase in {'cold', 'hot'}:
        assert counts['python_write_bytes'] == 0
        assert before_derived == after_derived
        assert result['state'] == 'READY'
    if args.phase == 'rebind':
        assert result['state'] == 'COMPLETE'
        new_binding = immutable_binding(book.root, result['backup_id'])
        assert new_binding == meta['binding'], 'New backup changed the immutable fixture closure or accounts'
    rss = usage.ru_maxrss * (1 if sys.platform == 'darwin' else 1024)
    return {'phase': args.phase, 'round': args.round, 'pid': os.getpid(),
            'result_contract': contract_result(result), 'result_state': result.get('state'),
            'progress': {k: result[k] for k in ('phase', 'reason', 'progress', 'budget_exhausted',
                         'verification_phase', 'verification_progress') if k in result},
            'elapsed_seconds': elapsed, 'cpu_user_seconds': usage.ru_utime - before_usage.ru_utime,
            'cpu_system_seconds': usage.ru_stime - before_usage.ru_stime,
            'peak_rss_bytes': rss, 'peak_rss_scope': 'FRESH_WORKER_PROCESS_LIFETIME_MAXIMUM',
            'resource_input_blocks': usage.ru_inblock - before_usage.ru_inblock,
            'resource_output_blocks': usage.ru_oublock - before_usage.ru_oublock,
            'io': counts, 'verification_metrics': dict(metrics),
            'derived_before': before_derived, 'derived_after': after_derived,
            'database_unchanged': True, 'fixture_binding': meta['binding']}


def child(args, root, phase, round_number=0):
    command = [sys.executable, str(Path(__file__).resolve()), '--worker', '--root', str(root),
               '--source', str(Path(args.source).resolve()), '--phase', phase, '--round', str(round_number),
               '--documents', str(args.documents), '--document-bytes', str(args.document_bytes),
               '--dependencies', str(args.dependencies), '--budget-seconds', str(args.budget_seconds)]
    env = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'}
    completed = subprocess.run(command, check=False, capture_output=True, text=True, env=env, timeout=args.timeout)
    if completed.returncode:
        raise RuntimeError(f'Isolated {phase} worker failed: {completed.stderr[-3000:]}')
    return json.loads(completed.stdout)


def run(args):
    if not (Path(args.source).resolve() / 'china_stock_sim').is_dir():
        raise ValueError('Source must contain china_stock_sim')
    with tempfile.TemporaryDirectory(prefix='backup-verification-benchmark-') as temporary:
        root = Path(temporary).resolve() / 'fixture'
        root.mkdir()
        (root / MARKER).write_text(json.dumps({'format': 1, 'purpose': 'offline-backup-benchmark'}) + '\n')
        (root / 'configs').mkdir()
        for name in CONFIGS:
            content = (REPOSITORY / 'configs' / name).read_text()
            if name in {'default.toml', 'preparation.toml'}:
                content = content.replace('enabled = true', 'enabled = false')
            (root / 'configs' / name).write_text(content)
        setup = child(args, root, 'setup')
        results = [child(args, root, 'cold'), child(args, root, 'hot')]
        assert results[0]['result_contract'] == results[1]['result_contract']
        for index in range(1, args.rebindings + 1):
            results.append(child(args, root, 'rebind', index))
            results.append(child(args, root, 'hot', index))
        continuation = []
        if args.resume:
            resume_root = Path(temporary).resolve() / 'resume-fixture'
            shutil.copytree(root, resume_root)
            # Proof keys are root-bound: copied proofs do not authorize this new root.
            for index in range(args.max_steps):
                row = child(args, resume_root, 'step', index)
                continuation.append(row)
                if row['result_state'] != 'WAITING':
                    break
            if not continuation or continuation[-1]['result_state'] != 'READY':
                raise AssertionError('Bounded fixture did not finish its explicit continuation')
            continuation.append(child(args, resume_root, 'hot', len(continuation)))
        source_files = sorted(Path(args.source).resolve().rglob('*.py'))
        source_identity = digest([(str(p.relative_to(Path(args.source).resolve())), file_hash(p)) for p in source_files])
        return {'state': 'PASS_FOR_ISOLATED_SCOPE', 'source': str(Path(args.source).resolve()),
                'source_tree_sha256': source_identity, 'script_sha256': file_hash(Path(__file__)),
                'shape': setup['shape'], 'fixture_binding': setup['binding'], 'setup_timing_excluded': True,
                'results': results, 'continuation': continuation,
                'limitations': ['Synthetic immutable documents/CAS referenced by a valid three-account ledger; not trading/model/backtest acceptance.',
                    'No real production backup or production database was opened.',
                    'Python explicit read bytes exclude SQLite native reads and do not measure physical storage I/O.',
                    'RSS is fresh single-process lifetime max including imports/instrumentation, never the sum of different workers.',
                    'OS page cache is not flushed; cold means validation proof cold.',
                    'Same-fixture comparisons use full stable result contract, closure path/hash set and account balances, excluding incidental timestamps/root/backup IDs.',
                    'Each rebind round creates a legitimate new isolated recovery point. Total proof growth from new points is separate from target-proof segment generation leaks.'],
                'temporary_fixture_removed_on_exit': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', default=str(REPOSITORY / 'src'))
    parser.add_argument('--output', type=Path)
    parser.add_argument('--documents', type=int, default=96)
    parser.add_argument('--document-bytes', type=int, default=1024 * 1024)
    parser.add_argument('--dependencies', type=int, default=4653)
    parser.add_argument('--rebindings', type=int, default=3)
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--budget-seconds', type=float, default=5.0)
    parser.add_argument('--max-steps', type=int, default=128)
    parser.add_argument('--timeout', type=int, default=300)
    parser.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--root', help=argparse.SUPPRESS)
    parser.add_argument('--phase', choices=['setup', 'cold', 'hot', 'rebind', 'step'], help=argparse.SUPPRESS)
    parser.add_argument('--round', type=int, default=0, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not (1 <= args.documents <= 512 and 1 <= args.document_bytes <= 8 * 1024 * 1024
            and 1 <= args.dependencies <= 20000 and 0 <= args.rebindings <= 10
            and 0 < args.budget_seconds <= 120 and 1 <= args.max_steps <= 512
            and 1 <= args.timeout <= 600):
        parser.error('Fixture dimensions/time limits exceed benchmark bounds')
    result = (fixture(args) if args.phase == 'setup' else measure(args)) if args.worker else run(args)
    raw = json.dumps(result, ensure_ascii=False, indent=2) + '\n'
    if args.output and not args.worker:
        args.output.write_text(raw)
        print(json.dumps({'state': result['state'], 'path': str(args.output),
                          'sha256': hashlib.sha256(raw.encode()).hexdigest()}))
    else:
        print(raw)


if __name__ == '__main__':
    main()
