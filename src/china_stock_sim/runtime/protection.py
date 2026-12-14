"""Incremental, fail-closed inventory of sealed references to runtime evidence.

Only derived protection metadata is written. This module never scans the ledger,
collects data, rotates active stderr, or deletes a file by itself.
"""

import hashlib
import json
import os
import re
import stat
import tempfile
import tomllib
from pathlib import Path

from china_stock_sim.common import audit_archive

from . import protection_json, protection_listing, protection_stream
from .recording import owned, record_exception
from .retention import BASE, _lock, maintenance_due

CACHE = BASE + '/protection.json'
SCHEMA = 1
ROOTS = ('logs/*.json', 'docs/**', audit_archive.DIRECTORY + '/*.evidence')
_REFERENCE = re.compile(rb'(?:logs/runtime/\d{4}-\d{2}-\d{2}/[0-9a-f]{32}\.jsonl|'
                        rb'data/backups/runtime/\d{4}-\d{2}-\d{2}/[0-9a-f]{64}'
                        rb'(?:\.tar\.gz|\.manifest\.json))')


class ProtectionScanError(ValueError):
    """Fixed diagnostics may identify a project source without its content."""

    def __init__(self, reason, source):
        self.reason = reason
        self.source = source
        super().__init__(reason)


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def _stamp(path):
    value = path.lstat()
    if not stat.S_ISREG(value.st_mode):
        raise ValueError('PROTECTION_UNSAFE_SOURCE')
    return [value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns]


def _identity(root, relative, previous=None):
    path = owned(root, relative)
    identity = {'file': _stamp(path)}
    if (previous and previous.get('file') == identity['file']
            and (not previous.get('object') or 'stored_bytes' in previous['object'])):
        if previous.get('object'):
            obj = previous['object']
            return {**previous, 'object': {**obj, 'file': _stamp(owned(root, obj['path']))}}
        return previous
    if relative.startswith(audit_archive.DIRECTORY + '/'):
        # Large files cannot be wrappers. Verify the filename-bound logical SHA
        # incrementally even when a raw original begins with the wrapper magic.
        if identity['file'][2] > len(audit_archive.MAGIC) + audit_archive._HEADER_LIMIT:
            if not re.fullmatch(r'[0-9a-f]{64}\.evidence', path.name):
                raise ValueError('PROTECTION_UNSAFE_SOURCE')
            return {**identity, 'logical_sha256': path.stem, 'logical_bytes': identity['file'][2]}
        layout = audit_archive.layout(root, relative)
        identity.update(logical_sha256=layout['sha256'], logical_bytes=layout['bytes'])
        if layout.get('object_ref'):
            obj = layout['object_ref']['_evidence_ref']
            identity['object'] = {'path': obj['path'], 'sha256': obj['stored_sha256'],
                                  'stored_bytes': obj['stored_bytes'], 'file': _stamp(owned(root, obj['path']))}
    return identity


def _advance_source(root, name, identity, state, room, max_json_nodes):
    size = identity.get('logical_bytes', identity['file'][2])
    if name.startswith('logs/'):
        return protection_json.advance(owned(root, name), size, state, room, max_json_nodes, _REFERENCE)
    if not identity.get('object'):
        item, cost = protection_stream.plain(owned(root, name), size, state, room, _REFERENCE)
        if (item.get('done') and identity.get('logical_sha256')
                and item['sha256'] != identity['logical_sha256']):
            raise ValueError('PROTECTION_ORIGINAL_HASH_MISMATCH')
        return item, cost

    from . import protection_inflate

    obj = identity['object']
    if obj['file'][2] != obj['stored_bytes']:
        raise ValueError('PROTECTION_COMPRESSED_OBJECT_INVALID')
    saved = state.get('inflate', {})
    raw_hash = protection_stream.Digest(state.get('hash'))
    stored_hash = protection_stream.Digest(state.get('stored_hash'))
    if raw_hash.count != state.get('offset', 0) or stored_hash.count != saved.get('hashed', 0):
        raise ValueError('PROTECTION_OFFSET_INVALID')
    references = set(state.get('references', ()))
    carry = bytes.fromhex(state.get('carry', ''))
    cost, replayed, done = 0, 0, False
    while cost < room and not done:
        saved, raw, compressed, charged, done = protection_inflate.advance(
            owned(root, obj['path']), saved, compressed_size=obj['stored_bytes'],
            logical_size=size, byte_budget=min(room - cost, protection_stream.CHUNK))
        if not done and not charged:
            break
        replayed += saved.get('last_replayed_bytes', 0) if raw else 0
        raw_hash.update(raw)
        stored_hash.update(compressed)
        carry = protection_stream.reference_scan(raw, carry, references, _REFERENCE)
        cost += charged
    if done:
        if (raw_hash.count != size or stored_hash.count != obj['stored_bytes']
                or raw_hash.hexdigest() != identity['logical_sha256']
                or stored_hash.hexdigest() != obj['sha256']):
            raise ValueError('PROTECTION_ORIGINAL_HASH_MISMATCH')
        return {'done': True, 'bytes': size, 'sha256': raw_hash.hexdigest(), 'json_nodes': 0,
                'references': sorted(references), 'source_type': 'TEXT_OR_ARCHIVED_BYTES',
                'replayed_logical_bytes': replayed}, cost
    return {'offset': raw_hash.count, 'hash': raw_hash.export(), 'stored_hash': stored_hash.export(),
            'inflate': saved, 'references': sorted(references), 'carry': carry.hex(),
            'replayed_logical_bytes': replayed}, cost


def _scan(root, relative, identity, maximum, max_json_nodes=1_000_000):
    size = identity.get('logical_bytes', identity['file'][2])
    if size > maximum:
        raise ProtectionScanError('PROTECTION_SOURCE_TOO_LARGE', relative)
    path = owned(root, relative)
    if relative.startswith(audit_archive.DIRECTORY + '/'):
        chunks = audit_archive.iter_evidence(root, relative, max_bytes=maximum)
    else:
        def stream():
            with path.open('rb') as handle:
                yield from iter(lambda: handle.read(1024 * 1024), b'')
        chunks = stream()
    checksum, references, previous, read_bytes = hashlib.sha256(), set(), b'', 0
    json_parts = [] if relative.startswith('logs/') else None
    for chunk in chunks:
        read_bytes += len(chunk)
        if read_bytes > maximum:
            raise ProtectionScanError('PROTECTION_SOURCE_TOO_LARGE', relative)
        checksum.update(chunk)
        if json_parts is not None:
            if read_bytes > 64 * 1024 * 1024:
                raise ProtectionScanError('PROTECTION_JSON_TOO_LARGE', relative)
            json_parts.append(chunk)
        text = (previous + chunk).replace(b'\\/', b'/').replace(b'\\u002f', b'/')
        references.update(match.group().decode('ascii') for match in _REFERENCE.finditer(text))
        previous = text[-512:]
    nodes = 0
    if json_parts is not None and read_bytes:
        pending = [json.loads(b''.join(json_parts))]
        while pending:
            item = pending.pop()
            nodes += 1
            if nodes > max_json_nodes:
                raise ProtectionScanError('PROTECTION_JSON_TOO_COMPLEX', relative)
            if isinstance(item, dict):
                pending.extend(item.keys())
                pending.extend(item.values())
            elif isinstance(item, list):
                pending.extend(item)
            elif isinstance(item, str):
                references.update(m.group().decode('ascii') for m in _REFERENCE.finditer(item.encode()))
    if _identity(root, relative, identity) != identity:
        raise ProtectionScanError('PROTECTION_SOURCE_CHANGED', relative)
    source_type = ('EMPTY_ARTIFACT' if read_bytes == 0 else
                   'JSON' if json_parts is not None else 'TEXT_OR_ARCHIVED_BYTES')
    return {'identity': identity, 'sha256': checksum.hexdigest(), 'bytes': read_bytes,
            'source_type': source_type, 'json_nodes': nodes,
            'references': sorted(references)}


def _read_cache(root):
    path = owned(root, CACHE)
    if not path.exists():
        return {'schema_version': SCHEMA, 'roots': list(ROOTS), 'sources': {}, 'targets': {}}
    if path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError('PROTECTION_CACHE_TOO_LARGE')
    value = json.loads(path.read_bytes())
    body = value['body']
    if (value.get('sha256') != hashlib.sha256(_encoded(body)).hexdigest()
            or body.get('schema_version') != SCHEMA or body.get('roots') != list(ROOTS)
            or not isinstance(body.get('sources'), dict) or not isinstance(body.get('targets'), dict)):
        raise ValueError('PROTECTION_CACHE_INVALID')
    return body


def _save_cache(root, value):
    path = owned(root, CACHE)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = _encoded({'body': value, 'sha256': hashlib.sha256(_encoded(value)).hexdigest()}) + b'\n'
    descriptor, temporary = tempfile.mkstemp(prefix='.protection-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _save_progress(root, cache):
    # Per-file validation is reusable; a partial cache is not deletion authority.
    cache.pop('manifest_hash', None)
    _save_cache(root, cache)


def _isolated_reference(root, cache, name, owners):
    """Only absent fixture paths from explicitly reviewed, immutable audit bytes qualify."""
    if name in cache['targets'] or not owners or any(
            not source.startswith(audit_archive.DIRECTORY + '/') for source in owners):
        return False
    path = owned(root, 'configs/runtime-evidence-scope.local.toml')
    if not path.is_file():
        return False
    reviewed = tomllib.loads(path.read_text()).get('isolated_archive_references', {})
    for source in owners:
        sha = Path(source).stem
        if (reviewed.get(sha) != name or not _REFERENCE.fullmatch(name.encode())
                or not name.startswith('data/backups/runtime/')
                or cache['sources'][source].get('sha256') != sha):
            return False
    return True


def _inventory(root, *, max_scan_files, max_scan_bytes, max_json_nodes=1_000_000):
    cache = _read_cache(root)
    progress = {'changed': False}
    try:
        return _advance_inventory(root, cache, progress, max_scan_files=max_scan_files,
                                  max_scan_bytes=max_scan_bytes, max_json_nodes=max_json_nodes)
    except Exception:
        if progress['changed'] or 'manifest_hash' in cache:
            _save_progress(root, cache)
        raise


def _advance_inventory(root, cache, progress, *, max_scan_files, max_scan_bytes, max_json_nodes):
    listing = cache.setdefault('listing', {})
    names, work = protection_listing.advance(root, listing, max_scan_files)
    if work['changed']:
        progress['changed'] = True
    if names is None:
        if progress['changed'] or 'manifest_hash' in cache:
            _save_progress(root, cache)
        return {'state': 'WAITING', 'reason': 'PROTECTION_ENUMERATION_PENDING',
                'reference_inventory_complete': False, 'bytes_scanned': 0,
                'entries_checked': work['entries_checked'], 'pending_directories': work['pending_directories']}
    missing = (set(cache['sources']) | set(cache.get('failed_sources', {})) | set(cache.get('cursors', {}))) - set(names)
    identities, issues = {}, []
    cursors = cache.setdefault('cursors', {})
    failures = cache.setdefault('failed_sources', {})
    used, reused, pending, changed = 0, 0, [], progress['changed']
    replayed = reserved_after_error = 0
    for name in names:
        known = cache['sources'].get(name)
        try:
            identity = _identity(root, name, (known or cursors.get(name, {})).get('identity'))
        except (OSError, ValueError):
            issues.append({'source': name, 'reason': 'PROTECTION_SOURCE_UNAVAILABLE'})
            continue
        identities[name] = identity
        fault = failures.get(name, {})
        if fault.get('identity') == identity and fault.get('parser_version') == protection_json.VERSION:
            issues.append({'source': name, 'reason': fault['reason'], 'skipped_unchanged': True})
            continue
        if known and known.get('identity') == identities[name]:
            reused += 1
            continue
        size = identities[name].get('logical_bytes', identities[name]['file'][2])
        if (name in cursors or size > max_scan_bytes
                or identity.get('object', {}).get('stored_bytes', 0) > max_scan_bytes
                or name.startswith('logs/') and size >= 1024 * 1024):
            room = max_scan_bytes - used - reserved_after_error
            if room <= 0:
                pending.append(name)
                continue
            saved = cursors.get(name, {})
            state = saved.get('position', {}) if saved.get('identity') == identity and saved.get('parser_version') == protection_json.VERSION else {}
            required = state.get('min_token_bytes', 0)
            if required > room:
                if required > max_scan_bytes:
                    issues.append({'source': name, 'reason': 'PROTECTION_TOKEN_SLICE_TOO_SMALL',
                                   'required_bytes': required, 'configured_bytes': max_scan_bytes,
                                   'cursor_bytes': state.get('offset', 0)})
                else:
                    pending.append(name)
                continue
            try:
                item, cost = _advance_source(root, name, identity, state, room, max_json_nodes)
                used += cost
                replayed += item.pop('replayed_logical_bytes', 0)
                if _identity(root, name, identity) != identity:
                    raise ProtectionScanError('PROTECTION_SOURCE_CHANGED', name)
                if item.pop('done', False):
                    cache['sources'][name] = {**item, 'identity': identity}
                    cursors.pop(name, None)
                    failures.pop(name, None)
                else:
                    cursors[name] = {'identity': identity, 'parser_version': protection_json.VERSION, 'position': item}
                    pending.append(name)
                changed = progress['changed'] = True
            except (OSError, ValueError) as exc:
                # The decoder may have consumed the grant before rejecting a late trailer/hash.
                # Reserve its remaining capacity without inventing a measured byte count.
                reserved_after_error += max(0, max_scan_bytes - used - reserved_after_error)
                reason = str(exc) if str(exc) in {'PROTECTION_JSON_INVALID', 'PROTECTION_JSON_TOKEN_LIMIT',
                    'PROTECTION_JSON_DEPTH_LIMIT', 'PROTECTION_JSON_NODE_LIMIT', 'PROTECTION_COMPRESSED_OBJECT_INVALID',
                    'PROTECTION_ORIGINAL_HASH_MISMATCH'} else 'PROTECTION_SOURCE_UNAVAILABLE'
                issues.append({'source': name, 'reason': reason, 'cursor_bytes': state.get('offset', 0)})
                if not isinstance(exc, (OSError, ProtectionScanError)):
                    failures[name] = {'identity': identity, 'reason': reason, 'parser_version': protection_json.VERSION}
                changed = progress['changed'] = True
            continue
        if used + reserved_after_error + size > max_scan_bytes:
            pending.append(name)
            continue
        try:
            cache['sources'][name] = _scan(root, name, identity, max_scan_bytes - used, max_json_nodes)
            failures.pop(name, None)
        except (OSError, ValueError) as exc:
            record_exception(exc, component='runtime.protection')
            reason = exc.reason if isinstance(exc, ProtectionScanError) else 'PROTECTION_SOURCE_INVALID'
            issues.append({'source': name, 'reason': reason})
            if isinstance(exc, json.JSONDecodeError):
                failures[name] = {'identity': identity, 'reason': reason, 'parser_version': protection_json.VERSION}
        used += size
        changed = True
        progress['changed'] = True
    base = {'source_count': len(names), 'sources_reused': reused, 'bytes_scanned': used,
            'scope': list(ROOTS), 'financial_database_scanned': False,
            'entries_checked': work['entries_checked'], 'replayed_logical_bytes': replayed,
            'unmeasured_error_reservation_bytes': reserved_after_error,
            'parser_version': protection_json.VERSION, 'node_budget': max_json_nodes}
    if missing:
        issues.append({'source': min(missing), 'reason': 'PROTECTION_PREVIOUS_SOURCE_MISSING'})
    if issues:
        if changed or 'manifest_hash' in cache:
            _save_progress(root, cache)
        problem = issues[0]
        position = (cursors.get(problem['source']) or {}).get('position', {})
        source_id = hashlib.sha256(_encoded([problem['source'], identities.get(problem['source'])])).hexdigest()
        return {**base, 'source_id': source_id, 'cursor_bytes': position.get('offset'), 'nodes_checked': position.get('nodes'),
                **problem, 'state': 'WAITING', 'blocked_sources': len(issues),
                'pending_sources': len(pending), 'reference_inventory_complete': False}
    if pending:
        if changed or 'manifest_hash' in cache:
            _save_progress(root, cache)
        piece = next((name for name in pending if name in cursors), None)
        position = cursors[piece]['position'] if piece else {}
        return {**base, 'state': 'WAITING', 'reason': 'PROTECTION_SCAN_PENDING',
                'source': piece, 'source_id': hashlib.sha256(_encoded([piece, identities.get(piece)])).hexdigest() if piece else None,
                'cursor_bytes': position.get('offset'), 'nodes_checked': position.get('nodes'),
                'pending_sources': len(pending), 'reference_inventory_complete': False}
    references = {}
    for source, row in cache['sources'].items():
        for ref in row['references']:
            references.setdefault(ref, []).append(source)
    protected = []
    isolated = {}
    target_cursors = cache.setdefault('target_cursors', {})
    for name in sorted(references):
        path = owned(root, name)
        try:
            stamp = _stamp(path)
        except FileNotFoundError:
            if _isolated_reference(root, cache, name, references[name]):
                isolated[name] = references[name]
                continue
            issues.append({'source': name, 'reason': 'PROTECTION_TARGET_UNAVAILABLE'})
            continue
        except OSError:
            issues.append({'source': name, 'reason': 'PROTECTION_TARGET_UNAVAILABLE'})
            continue
        target = cache['targets'].get(name)
        if not target or target.get('identity') != stamp:
            cursor = target_cursors.get(name, {})
            state = cursor.get('position', {}) if cursor.get('identity') == stamp else {}
            room = max_scan_bytes - used
            if not room and stamp[2]:
                pending.append(name)
                continue
            item, consumed = protection_stream.plain(path, stamp[2], state, room)
            used += consumed
            if _stamp(path) != stamp:
                raise ValueError('PROTECTION_TARGET_CHANGED')
            if not item.get('done'):
                target_cursors[name] = {'identity': stamp, 'position': item}
                pending.append(name)
                changed = progress['changed'] = True
                continue
            target = {'identity': stamp, 'sha256': item['sha256']}
            cache['targets'][name] = target
            target_cursors.pop(name, None)
            changed = progress['changed'] = True
        protected.append({'path': name, 'sha256': target['sha256']})
    if issues or pending:
        if changed or 'manifest_hash' in cache:
            _save_progress(root, cache)
        first = issues[0] if issues else {'source': pending[0], 'reason': 'PROTECTION_TARGET_SCAN_PENDING'}
        position = target_cursors.get(first['source'], {}).get('position', {})
        return {**base, **first, 'state': 'WAITING', 'bytes_scanned': used, 'cursor_bytes': position.get('offset'),
                'pending_targets': len(issues) + len(pending), 'reference_inventory_complete': False}
    # No deletion authority is returned for a moving source or target inventory.
    if (any(_stamp(owned(root, r['path'])) != cache['targets'][r['path']]['identity'] for r in protected)
            or any(owned(root, name).exists() or not _isolated_reference(root, cache, name, owners)
                   for name, owners in isolated.items())):
        raise ValueError('PROTECTION_TARGET_CHANGED')
    if not protection_listing.current(root, listing) or any(
            _identity(root, name, identity) != identity for name, identity in identities.items()):
        raise ValueError('PROTECTION_SOURCE_CHANGED')
    manifest_hash = hashlib.sha256(_encoded({'sources': identities, 'references': protected,
                                            'isolated_references': isolated})).hexdigest()
    if changed or cache.get('manifest_hash') != manifest_hash:
        cache['manifest_hash'] = manifest_hash
        _save_cache(root, cache)
    return {**base, 'bytes_scanned': used, 'state': 'READY',
            'reference_inventory_complete': True, 'protected_references': protected,
             'manifest_path': CACHE, 'manifest_hash': manifest_hash, 'isolated_references': isolated}


def protection_inventory(root, *, max_scan_files=20_000, max_scan_bytes=512 * 1024 * 1024,
                         max_json_nodes=1_000_000):
    """Collect/cache references only. A limit, missing source or bad archive fails closed."""
    try:
        if (any(type(v) is not int or v < 1 for v in (max_scan_files, max_scan_bytes, max_json_nodes))
                or max_json_nodes > 10_000_000):
            raise ValueError('PROTECTION_LIMIT_INVALID')
        root = Path(root).resolve(strict=True)
        with _lock(root, protection=True):
            return _inventory(root, max_scan_files=max_scan_files, max_scan_bytes=max_scan_bytes,
                              max_json_nodes=max_json_nodes)
    except BlockingIOError:
        return {'state': 'BUSY', 'reason': 'PROTECTION_LOCKED', 'reference_inventory_complete': False}
    except Exception as exc:
        record_exception(exc, component='runtime.protection')
        result = {'state': 'WAITING', 'reason': 'PROTECTION_INVENTORY_UNAVAILABLE',
                  'reference_inventory_complete': False}
        if isinstance(exc, ProtectionScanError):
            result.update(reason=exc.reason, source=exc.source)
        return result


def _generation_guard(root, proof):
    cache = None

    def still_current():
        nonlocal cache
        try:
            if cache is None:
                cache = _read_cache(root)
            if cache.get('manifest_hash') != proof['manifest_hash'] or not protection_listing.current(root, cache['listing']):
                return False
            for name, row in cache['sources'].items():
                if _identity(root, name, row['identity']) != row['identity']:
                    return False
            for name, owners in proof.get('isolated_references', {}).items():
                if owned(root, name).exists() or not _isolated_reference(root, cache, name, owners):
                    return False
            return all(_stamp(owned(root, row['path'])) == cache['targets'][row['path']]['identity']
                       for row in proof['protected_references'])
        except (OSError, KeyError, TypeError, ValueError):
            return False

    return still_current


def maintain_runtime(root, *, now=None):
    """Homepage hook: cache changed references, then at most one daily maintenance."""
    proof = protection_inventory(root)
    if proof.get('reference_inventory_complete') is not True:
        return proof
    result = maintenance_due(root, now=now, protected_references=proof['protected_references'],
                             reference_inventory_complete=True, protection_guard=_generation_guard(root, proof))
    return {**result, 'protection_manifest': proof['manifest_path'],
            'protection_hash': proof['manifest_hash'],
            'protected_reference_count': len(proof['protected_references'])}
