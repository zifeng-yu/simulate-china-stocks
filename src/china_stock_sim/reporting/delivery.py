"""Immutable report input and exports for an intermediate workflow capture."""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from china_stock_sim.ledger.backup_links import owned_regular
from china_stock_sim.ledger.document_objects import file_identity
from china_stock_sim.market.storage import atomic_text, digest, write_json
from china_stock_sim.reporting import account_cache


def directory(settings, backup_id):
    if not re.fullmatch(r'daily-workflow-[a-f0-9]{64}', backup_id):
        raise ValueError('报告捕获标识无效')
    return owned_regular(settings.root, Path('reports/workflow-deliveries') / backup_id)


def checksum(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def pin(settings, backup_id, body, fragments, assets, published):
    folder = directory(settings, backup_id)
    folder.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder.parent, prefix='.pin-') as tmp:
        staging = Path(tmp) / 'release'
        staging.mkdir()
        members = {}
        for source, expected in assets.items():
            name = source.relative_to(settings.root / 'reports').as_posix()
            destination = owned_regular(staging, name)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
            if checksum(destination) != expected:
                raise ValueError('捕获报告资源摘要不符')
            members[name] = expected
        bundle = {'body': body, 'accounts': fragments, 'files': members, 'published': published,
                  'index': settings.report.relative_to(settings.root / 'reports').as_posix()}
        write_json(staging / 'inputs.json', bundle)
        write_json(staging / 'capture.json', {'backup_id': backup_id, 'input_sha256': checksum(staging / 'inputs.json'),
                                              'published': published})
        if not folder.exists():
            os.rename(staging, folder)
    return check_inputs(settings, backup_id, published)


def pin_published(settings, backup_id, published):
    # The caller has verified the live financial revision and release proof under the workflow lock.
    receipt = owned_regular(settings.root, settings.report.parent.relative_to(settings.root) / '.publication.json')
    release = json.loads(receipt.read_text())
    if release['published'] != published:
        raise ValueError('正式报告已切换修订')
    assets = {owned_regular(settings.root, name): expected for name, expected in release['files'].items()}
    if settings.report not in assets:
        raise ValueError('缺少正式交易报告')
    return pin(settings, backup_id, None, [], assets, published)


def _read_inputs(folder, backup_id, published=None):
    meta = json.loads(owned_regular(folder, 'capture.json').read_text())
    if meta['backup_id'] != backup_id or (published is not None and meta['published'] != published):
        raise ValueError('修订报告输入不一致')
    raw = owned_regular(folder, 'inputs.json').read_bytes()
    if hashlib.sha256(raw).hexdigest() != meta['input_sha256']:
        raise ValueError('修订报告输入不一致')
    bundle = json.loads(raw)
    if bundle['published'] != meta['published']:
        raise ValueError('报告修订不一致')
    return meta, bundle


def check_inputs(settings, backup_id, published, *, verify_assets=False):
    folder = directory(settings, backup_id)
    meta, bundle = _read_inputs(folder, backup_id, published)
    if verify_assets:
        _verify_assets(settings, folder, meta, bundle['files'])
    return {'state': 'READY', 'published': published}


def _verify_assets(settings, folder, captured, files):
    key = 'delivery-' + folder.name + '.json'
    try:
        previous = account_cache.receipt(settings.root, key)
        guards = previous['files'] if previous['inputs'] == captured['input_sha256'] else {}
        if not isinstance(guards, dict):
            guards = {}
    except (ValueError, OSError, KeyError, TypeError):
        guards = {}
    current = {}
    for name, expected in files.items():
        path = owned_regular(folder, name)
        stamp = file_identity(path)
        if guards.get(name) != [expected, stamp]:
            if checksum(path) != expected or file_identity(path) != stamp:
                raise ValueError('归档报告附件损坏')
        current[name] = [expected, stamp]
    if current != guards:
        try:
            account_cache.save_receipt(settings.root, key, {'inputs': captured['input_sha256'], 'files': current})
        except OSError:
            pass  # Verified content remains usable if the derived cache is unavailable.


def source_directory(settings, backup_id):
    folder = directory(settings, backup_id)
    return owned_regular(settings.root, Path("data/state/workflow-report-sources") / folder.name)


def _frozen_market(repository, destination):
    """Clone an idle rollback-mode SQLite database, or use SQLite's online snapshot."""
    with repository.writer(), repository.connection() as source:
        if source is None:
            return None
        source.execute("BEGIN")
        source.execute("SELECT rootpage FROM sqlite_master LIMIT 1").fetchone()
        path = repository.path
        if (sys.platform == "darwin" and source.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
                and not path.with_name(path.name + "-journal").exists()):
            copied = subprocess.run(["/bin/cp", "-c", str(path), str(destination)], capture_output=True)
            if copied.returncode == 0:
                return checksum(destination)
        with closing(sqlite3.connect(destination)) as target:
            source.backup(target)
        return checksum(destination)


def pin_source(settings, ledger, backup_id, published, sampled_at, planning=None):
    """Protect the market index and captured ledger before doing any historical report audit."""
    if directory(settings, backup_id).is_dir():
        return check_inputs(settings, backup_id, published, verify_assets=True)
    folder = source_directory(settings, backup_id)
    folder.parent.mkdir(parents=True, exist_ok=True)
    if not folder.exists():
        capture = owned_regular(settings.root, "data/backups/ledger/" + backup_id + "/capture.json")
        with tempfile.TemporaryDirectory(dir=folder.parent, prefix=".capture-") as tmp:
            staged = Path(tmp) / "source"
            staged.mkdir()
            market_path = staged / "market.sqlite3"
            market_sha = _frozen_market(ledger.market.repository, market_path)
            payload = {"backup_id": backup_id, "published": published, "sampled_at": sampled_at,
                       "ledger_capture": checksum(capture), "market_sha256": market_sha,
                       "planning": planning}
            write_json(staged / "source.json", {"data": payload, "sha256": digest(payload)})
            os.rename(staged, folder)
    source = _read_source(settings, backup_id)
    ledger_meta = owned_regular(settings.root, "data/backups/ledger/" + backup_id + "/capture.json")
    data_path = owned_regular(folder, "market.sqlite3")
    if (source["published"] != published or checksum(ledger_meta) != source["ledger_capture"]
            or bool(source["market_sha256"]) != data_path.is_file()):
        raise ValueError("固定报告修订不一致")
    return {"state": "READY", "published": published}


def _read_source(settings, backup_id):
    raw = json.loads(owned_regular(source_directory(settings, backup_id), "source.json").read_bytes())
    if raw["sha256"] != digest(raw["data"]) or raw["data"]["backup_id"] != backup_id:
        raise ValueError("固定报告输入损坏")
    return raw["data"]


def materialize(settings, backup_id, deadline=None):
    from china_stock_sim.config import load_settings
    from china_stock_sim.ledger import LedgerService
    from china_stock_sim.ledger.store import read_snapshot
    from china_stock_sim.market.contracts import aware_time
    from china_stock_sim.market.service import MarketDataService
    from china_stock_sim.reporting.ledger import write_ledger_report

    source = _read_source(settings, backup_id)
    captured = owned_regular(settings.root, "data/backups/ledger/" + backup_id)
    meta = owned_regular(captured, "capture.json")
    if checksum(meta) != source["ledger_capture"]:
        raise ValueError("固定账本捕获发生变化")
    record = json.loads(meta.read_bytes())
    db = owned_regular(captured, "ledger.sqlite3")
    def verify_original(path, expected):
        key = "source-" + backup_id + "-" + path.name + ".json"
        identity = file_identity(path)
        try:
            if account_cache.receipt(settings.root, key) == [expected, identity]:
                return
        except (ValueError, OSError, TypeError):
            pass
        if checksum(path) != expected or file_identity(path) != identity:
            raise ValueError("固定报告原件损坏")
        account_cache.save_receipt(settings.root, key, [expected, identity])
    verify_original(db, record["database_sha256"])
    configuration = owned_regular(captured, "configuration")
    for item in record["configuration"]:
        if checksum(owned_regular(configuration, item["path"])) != item["sha256"]:
            raise ValueError("固定配置原件损坏")
    captured_settings = load_settings(configuration)
    frozen = replace(captured_settings, root=settings.root, database=db,
                     report=settings.root / captured_settings.report.relative_to(configuration))
    market = MarketDataService(settings.root)
    market.repository.path = owned_regular(source_directory(settings, backup_id), "market.sqlite3")
    expected = source["market_sha256"]
    if expected:
        verify_original(market.repository.path, expected)
    elif market.repository.path.exists():
        raise ValueError("固定报告行情损坏")
    when = aware_time(source["sampled_at"])
    class CapturedReportLedger(LedgerService):
        def _now(self):
            return when

        def _mutate(self, *args, **kwargs):
            raise ValueError("固定报告账本只读")

    book = CapturedReportLedger(frozen, market=market)
    with account_cache.captured_headers(backup_id):
        write_ledger_report(frozen, read_snapshot(frozen), ledger=book, capture_id=backup_id,
                            deadline=deadline, planning=source.get("planning"))
    return check_inputs(settings, backup_id, source["published"], verify_assets=True)


def finish(settings, backup_id, *, deadline=None):
    from china_stock_sim.reporting.ledger import apply_ledger_theme
    from china_stock_sim.reporting.trading_ui import render_account

    folder = directory(settings, backup_id)
    if not folder.exists():
        if not source_directory(settings, backup_id).is_dir():
            return None
        materialize(settings, backup_id, deadline)
    receipt = owned_regular(folder, 'delivery.json')
    # A sealed export still checks every named asset. Retain only the small export
    # projection of the SHA-checked input, never the captured report body.
    projection_key = 'export-' + backup_id + '.json'
    originals = [owned_regular(folder, n) for n in ('capture.json', 'inputs.json')]
    stamps = [file_identity(path) for path in originals]
    meta = bundle = None
    if receipt.is_file():
        try:
            saved = account_cache.receipt(settings.root, projection_key)
            if (saved['stamps'] == stamps and saved['backup_id'] == backup_id
                    and saved['meta'] == json.loads(originals[0].read_bytes())
                    and isinstance(saved['bundle']['files'], dict)):
                meta, bundle = saved['meta'], saved['bundle']
        except (KeyError, ValueError, OSError, TypeError):
            pass
    if bundle is None:
        meta, bundle = _read_inputs(folder, backup_id)
        if stamps != [file_identity(path) for path in originals]:
            raise ValueError('修订报告输入发生变化')
        try:
            account_cache.save_receipt(settings.root, projection_key, {
                'backup_id': backup_id, 'stamps': stamps, 'meta': meta,
                'bundle': {k: bundle[k] for k in ('files', 'index')}})
        except OSError:
            pass
    index = owned_regular(folder, bundle['index'])
    files = bundle['files']
    if receipt.exists():
        saved = json.loads(receipt.read_text())
        if (saved.get('state') != 'COMPLETE' or saved.get('backup_id') != backup_id
                or saved.get('published') != meta['published'] or saved.get('exports_sha256') != digest(files)
                or saved['input_sha256'] != meta['input_sha256']
                or files.get(bundle['index'], saved['index_sha256']) != saved['index_sha256']):
            raise ValueError('归档报告交付摘要不符')
        _verify_assets(settings, folder, meta, {**files, bundle['index']: saved['index_sha256']})
        if stamps != [file_identity(path) for path in originals]:
            raise ValueError('修订报告输入发生变化')
        return saved
    _verify_assets(settings, folder, meta, files)
    body = bundle['body']
    for idx, item in enumerate(bundle['accounts']):
        marker = f'<!--workflow-account-{idx}-->'
        if body.count(marker) != 1:
            raise ValueError('归档报告账户位置不一致')
        body = body.replace(marker, render_account(**item), 1)
    if body is not None:
        atomic_text(index, apply_ledger_theme(body))
    elif bundle['index'] not in bundle['files']:
        raise ValueError('捕获的正式报告缺少原件')
    result = {'state': 'COMPLETE', 'backup_id': backup_id, 'input_sha256': meta['input_sha256'],
              'index_sha256': files[bundle['index']] if body is None else checksum(index), 'exports_sha256': digest(bundle['files']),
              'published': meta['published']}
    write_json(receipt, result)
    # Inputs, assets and the final export now supersede this private working copy.
    source = source_directory(settings, backup_id)
    if source.is_dir():
        for name in ("market.sqlite3", "source.json"):
            owned_regular(source, name).unlink(missing_ok=True)
        source.rmdir()
    return result
