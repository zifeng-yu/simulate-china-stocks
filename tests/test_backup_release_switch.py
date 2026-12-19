"""Cross-release archive verification against the same captured evidence."""

import json

import pytest
from test_backup_verification_resume import archive, object_book, saved_manifest

from china_stock_sim.common import validator_sources
from china_stock_sim.ledger import (
    backup_proofs,
    backup_verification,
    decision_evidence,
    maintenance,
    validator_release,
)
from china_stock_sim.ledger.kernel import digest

assert object_book


def issued(book):
    saved = archive(book)
    assert book.verify_backup_step(saved['backup_id'], budget_seconds=60)['state'] == 'READY'
    manifest = saved_manifest(book, saved)
    key = decision_evidence._validation_key(book.root, backup_proofs.KIND, digest(manifest))
    return saved, decision_evidence._receipt_path(book.root, key)


def switch(monkeypatch, rules):
    monkeypatch.setattr(decision_evidence, 'verification_identity', lambda: '9' * 64)
    monkeypatch.setattr(backup_verification, 'verification_identity', lambda: '9' * 64)
    monkeypatch.setattr(validator_sources, 'sealed_rules', lambda: rules.copy())


@pytest.mark.parametrize('change', [None, 'strategy', 'core', 'closure', 'members'])
def test_second_release_executes_only_dependent_phases(object_book, monkeypatch, change):
    saved, _ = issued(object_book)
    rules = validator_sources.sealed_rules()
    if change:
        rules[change] = digest('new rule')
    switch(monkeypatch, rules)
    phases = []
    run = backup_verification._phase

    def observe(progress, name, function):
        phases.append(name)
        return run(progress, name, function)

    monkeypatch.setattr(backup_verification, '_phase', observe)
    result = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert result['state'] == 'READY' and result['verification_progress']['durable_proof']
    assert phases == ([change] if change else []) + (['closure'] if change == 'members' else []) + ['final']
    assert object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)['verification_phase'] == 'cached'


@pytest.mark.parametrize('damage', ['identical', 'corrupt', 'segment', 'unknown_issuer'])
def test_mixed_issuer_evidence_and_damage(object_book, monkeypatch, damage):
    monkeypatch.setattr(decision_evidence, 'verification_identity', lambda: '6' * 64)
    monkeypatch.setattr(backup_verification, 'verification_identity', lambda: '6' * 64)
    saved, path = issued(object_book)
    envelope = json.loads(path.read_bytes())
    prior = envelope['verification']
    rules = prior['details'].pop('sealed_rules')
    envelope['sha256'] = digest(prior)
    path.write_text(json.dumps(envelope))
    monkeypatch.setattr(validator_release, 'REVIEWED_LEGACY_SEALS',
                        {envelope['sha256'] if damage != 'unknown_issuer' else '7' * 64: prior['validator']})
    monkeypatch.setattr(validator_release, 'REVIEWED_SEALED_RULES', rules)
    switch(monkeypatch, rules)
    folder = (object_book.root / saved['manifest']).parent
    name = saved['evidence']['files'][0]['path']
    member = folder / 'evidence' / name
    if damage in {'identical', 'corrupt'}:
        raw = member.read_bytes()
        member.unlink()
        member.write_bytes(raw if damage == 'identical' else b'broken')
        # Preserve the original archive mode when replacing just the inode.
        match = next(i for i in backup_proofs._read_segment(object_book.root, prior, prior['segments'][0])
                     if i['path'] == str(member.relative_to(object_book.root)))
        member.chmod(match['mode'])
    if damage == 'segment':
        backup_proofs._segment_path(object_book.root, prior['identity'], 0).write_bytes(b'{}')
    calls = []
    check = maintenance._verified_backup_file

    def record(*args, **kwargs):
        calls.append(args[1])
        return check(*args, **kwargs)

    monkeypatch.setattr(maintenance, '_verified_backup_file', record)
    r = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    if damage == 'corrupt':
        assert r['state'] == 'INTEGRITY_ERROR' and 'ledger.sqlite3' not in calls
    elif damage == 'identical':
        assert r['state'] == 'READY' and calls == [str(member.relative_to(object_book.root))]
    else:
        assert r['state'] == 'READY' and 'ledger.sqlite3' in calls
        assert not r['verification_progress']['reused_phases']


def test_running_release_cannot_finish_after_switch(object_book, monkeypatch):
    saved = archive(object_book)
    before = maintenance._remember_backup

    def interrupted(*args, **kwargs):
        monkeypatch.setattr(validator_sources, '_DRIFT', True)
        return before(*args, **kwargs)

    monkeypatch.setattr(maintenance, '_remember_backup', interrupted)
    result = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert result['state'] == 'WAITING' and result['reason'] == 'BACKUP_VALIDATOR_RELEASE_CHANGED'
    assert object_book.verify_backup(saved['backup_id'])['reason'] == 'BACKUP_VALIDATOR_RELEASE_CHANGED'


@pytest.mark.parametrize(('name', 'old', 'new', 'affected'), [
    ('ledger/account_policies.py', b'index mismatch', b'changed index', {'strategy'}),
    ('ledger/backup_verification.py', b'if relative in layouts:', b'if relative not in layouts:', {'members'}),
    ('ledger/schema.py', b'if not rows:', b'if len(rows) < 2:', {'core'}),
    ('ledger/backup_verification.py', b'if path in active or', b'if path not in active or', {'closure'}),
    ('market/evidence.py', b'from ', b'UNRELATED_EXPORT_REVISION = 2\nfrom ', set()),
    ('__init__.py', b'0.1.0', b'0.2.0', set()),
])
def test_actual_source_dependency_ownership(monkeypatch, name, old, new, affected):
    before = validator_sources.sealed_rules()
    assert old in validator_sources.source_bytes(name)
    try:
        monkeypatch.setitem(validator_sources._SOURCES, name, validator_sources.source_bytes(name).replace(old, new, 1))
        validator_sources._sealed_rules.cache_clear()
        after = validator_sources.sealed_rules()
        assert {key for key in before if before[key] != after[key]} == affected
    finally:
        validator_sources._sealed_rules.cache_clear()


def test_live_process_observes_release_switch_before_lazy_import(tmp_path):
    import os
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    package = Path(validator_sources.__file__).parents[1]
    clone = tmp_path / 'china_stock_sim'
    (clone / 'common').mkdir(parents=True)
    shutil.copyfile(package / '__init__.py', clone / '__init__.py')
    shutil.copyfile(Path(validator_sources.__file__), clone / 'common/validator_sources.py')
    probe = clone / 'rule.py'
    probe.write_text('rule = 1\n')
    script = """
from pathlib import Path
from china_stock_sim.common import validator_sources as src
p = Path('china_stock_sim/rule.py')
assert src.release_current() and src.source_bytes('rule.py') == b'rule = 1\\n'
p.write_text('rule = 2\\n')
assert not src.release_current() and src.source_bytes('rule.py') == b'rule = 1\\n'
p.write_text('rule = 1\\n')
assert not src.release_current()
"""
    subprocess.run([sys.executable, '-c', script], cwd=tmp_path,
                   env={**os.environ, 'PYTHONPATH': str(tmp_path)}, check=True, timeout=30)


def test_seal_checkpoint_preserves_only_matching_units():
    from china_stock_sim.ledger.archive_rules import retained_progress

    rules = validator_sources.sealed_rules()
    old = dict(root='/example', backup_id='manual-1', manifest_sha256='a' * 64,
               manifest_digest='b' * 64, manifest_identity=[1, 2, 3, 4, 5], validator='c' * 64, rules=rules)
    saved = dict(binding=old, results={'member:1': 1, 'original:1': True, 'core:database': 3},
                 guards={}, closure={'table_index': 1}, completed_units=4)
    new = {**old, 'validator': 'd' * 64, 'rules': {**rules, 'strategy': 'e' * 64}}
    kept, reason = retained_progress(saved, new)
    assert reason == 'ARCHIVE_RULES_CHANGED' and kept['binding'] == new
    assert set(kept['results']) == {'core:database', 'member:1'} and kept['closure'] == saved['closure']
    with pytest.raises(ValueError):
        retained_progress(saved, {**new, 'backup_id': 'another-backup'})


def test_unfinished_unit_is_never_published_across_release_switch(object_book, monkeypatch):
    saved = archive(object_book)
    original = backup_verification.Progress.completed

    def switch_after_unit(self):
        original(self)
        monkeypatch.setattr(validator_sources, '_DRIFT', True)
        self.deadline = 0

    monkeypatch.setattr(backup_verification.Progress, 'completed', switch_after_unit)
    r = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert (r['state'], r['reason']) == ('WAITING', 'BACKUP_VALIDATOR_RELEASE_CHANGED')
    assert not backup_verification._progress_path(object_book.root, saved['backup_id']).exists()


def test_relative_helper_change_invalidates_only_its_consumer(monkeypatch):
    owner = 'ledger/account_policies.py'
    helper = 'ledger/receipt_test_helper.py'
    source = validator_sources.source_bytes(owner).replace(
        b'def verified_policy(root, row):\n',
        b'def verified_policy(root, row):\n    from .receipt_test_helper import rule\n    rule()\n')
    try:
        monkeypatch.setitem(validator_sources._SOURCES, owner, source)
        monkeypatch.setitem(validator_sources._SOURCES, helper, b'def rule():\n    return 1\n')
        validator_sources._sealed_rules.cache_clear()
        before = validator_sources.sealed_rules()
        monkeypatch.setitem(validator_sources._SOURCES, helper, b'def rule():\n    return 2\n')
        validator_sources._sealed_rules.cache_clear()
        after = validator_sources.sealed_rules()
        assert {name for name in before if before[name] != after[name]} == {'strategy'}
    finally:
        validator_sources._sealed_rules.cache_clear()


def test_future_releases_use_manifest_lookup_after_restart(object_book, tmp_path):
    import os
    import shutil
    import subprocess
    import sys
    from datetime import datetime
    from pathlib import Path

    from china_stock_sim.ledger import LedgerService

    package = Path(validator_sources.__file__).parents[1]
    clone = tmp_path / 'release' / 'china_stock_sim'
    shutil.copytree(package, clone, ignore=shutil.ignore_patterns('__pycache__'))
    version_file = clone / '__init__.py'
    original = version_file.read_text()
    book = LedgerService(object_book.settings, test_mode=True,
                         clock=lambda: datetime.fromisoformat('2027-12-31T23:59:50+08:00'))
    saved, proof_path = issued(book)
    assert '20271231' in saved['backup_id']
    code = """
import json, sys
from pathlib import Path
from china_stock_sim.config import load_settings
from china_stock_sim.ledger import LedgerService, backup_proofs, decision_evidence
from china_stock_sim.common import validator_sources
assert Path(backup_proofs.__file__).is_relative_to(Path.cwd())
book = LedgerService(load_settings(Path(sys.argv[1])), test_mode=True)
# Simulate an inventory in which more than the bounded candidates precede this root.
backup_proofs.candidate_keys = lambda *args, **kwargs: iter(())
result = book.verify_backup_step(sys.argv[2], budget_seconds=60)
print(json.dumps([decision_evidence.verification_identity(), result]))
"""
    def probe():
        output = subprocess.check_output([sys.executable, '-c', code, str(book.root), saved['backup_id']],
                cwd=clone.parent, env={**os.environ, 'PYTHONPATH': str(clone.parent)}, text=True, timeout=60)
        issuer, result = json.loads(output)
        assert result['state'] == 'READY'
        return issuer, result
    version_file.write_text(original.replace('0.1.0', '0.2.17'))
    # Run the same checked-hash compilation as setup, then replace this module with
    # equal-length bytes and identical mtime to exercise the deployment edge.
    subprocess.run([sys.executable, '-m', 'compileall', '-q', '-f', '--invalidation-mode',
                    'checked-hash', str(version_file)], check=True)
    old_stamp = version_file.stat().st_mtime_ns
    first, result = probe()
    assert set(result['verification_progress']['reused_phases']) == set(validator_sources.sealed_rules())
    manifest_hash = digest(saved_manifest(book, saved))
    key = backup_proofs._located_key(book.root, manifest_hash)
    assert key and key != proof_path.stem
    # The next issuer is unknown to the legacy registry. It must find the just-published root.
    proof_path.unlink()
    version_file.write_text(original.replace('0.1.0', '0.3.18'))
    os.utime(version_file, ns=(old_stamp, old_stamp))
    second, result = probe()
    assert second != first and set(result['verification_progress']['reused_phases']) == set(validator_sources.sealed_rules())
    assert probe()[1]['verification_phase'] == 'cached'
    assert book.restore_backup(saved['backup_id'], tmp_path / 'restored')['state'].startswith('RESTORED')


@pytest.mark.parametrize('bad_key', ['../outside', 'f' * 64])
def test_invalid_lookup_cannot_authorize_another_receipt(object_book, monkeypatch, bad_key):
    # Use two unregistered issuers and an empty inventory to isolate the lookup hint.
    monkeypatch.setattr(decision_evidence, 'verification_identity', lambda: '6' * 64)
    monkeypatch.setattr(backup_verification, 'verification_identity', lambda: '6' * 64)
    saved, _ = issued(object_book)
    checksum = digest(saved_manifest(object_book, saved))
    hint = backup_proofs._locator(object_book.root, checksum)
    hint.write_text(bad_key)
    rules = validator_sources.sealed_rules()
    switch(monkeypatch, rules)
    monkeypatch.setattr(backup_proofs, 'candidate_keys', lambda *args, **kwargs: iter(()))
    assert list(backup_proofs.transferable(object_book.root, saved['backup_id'], checksum, rules)) == []
    assert object_book.verify_backup(saved['backup_id'])['state'] == 'READY'
    assert hint.read_text() == bad_key
    result = object_book.verify_backup_step(saved['backup_id'], budget_seconds=60)
    assert result['state'] == 'READY' and not result['verification_progress']['reused_phases']
    assert hint.read_text() != bad_key


def test_reviewed_local_import_split_preserves_rules_but_not_rebinding(monkeypatch):
    owner = 'ledger/decision_evidence.py'
    current = validator_sources.source_bytes(owner)
    first = b'    from china_stock_sim.ledger.backup_links import identity as link_identity'
    second = b'    from china_stock_sim.ledger.backup_links import owned_regular'
    joined = first + b', owned_regular'
    combined = current.replace(first + b'\n' + second, joined, 1)
    assert combined != current
    before = validator_sources.sealed_rules()
    try:
        monkeypatch.setitem(validator_sources._SOURCES, owner, combined)
        validator_sources._sealed_rules.cache_clear()
        assert validator_sources.rule_bytes(owner) == current
        assert validator_sources.source_bytes(owner) == combined
        assert validator_sources.sealed_rules() == before
        changed = combined.replace(joined, joined + b' as other', 1)
        monkeypatch.setitem(validator_sources._SOURCES, owner, changed)
        validator_sources._sealed_rules.cache_clear()
        assert validator_sources.rule_bytes(owner) == changed
        assert validator_sources.sealed_rules() != before
        literal = b"example = '''\n" + joined + b"\n'''"
        assert validator_sources.normalized_rule_bytes(owner, literal) == literal
    finally:
        validator_sources._sealed_rules.cache_clear()


def test_strict_document_hash_and_replay_keys_match_ledger():
    for body in ({}, {'中文': [None, True, False, 9223372036854775808, '\t"\\', {'x': -7}]}):
        assert decision_evidence._strict_document_digest(body) == digest(body)
    for parts in (['binding', 'plans', 'S1', '含中文'], ['original', 'strategy_decisions', 'LLM', 'a"\n']):
        assert backup_verification.hashlib.sha256(backup_verification._encoded(parts)).hexdigest() == digest(parts)


@pytest.mark.parametrize('raw', [b'{"a":0,"a":1}', b'{"x":1.0}', b'{"x":NaN}', b'{"x":Infinity}'])
def test_document_fast_digest_cannot_accept_invalid_json(tmp_path, raw):
    expected = digest({'a': 1})
    relative = f'data/plans/test/{expected}.json'
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    path.write_bytes(raw)
    with pytest.raises(decision_evidence.LedgerError):
        decision_evidence.read_business_document(tmp_path, {'path': relative, 'content_hash': expected})
