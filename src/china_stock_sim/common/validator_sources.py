"""Installed verification sources captured before application modules are imported."""

import ast
import hashlib
import os
from functools import lru_cache
from importlib.util import resolve_name
from pathlib import Path

_PACKAGE = Path(__file__).resolve().parents[1]


def _paths():
    return sorted(_PACKAGE.rglob('*.py'))


def _stamp(path):
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _capture():
    paths = _paths()
    stamps = {p: _stamp(p) for p in paths}
    sources = {p.relative_to(_PACKAGE).as_posix(): p.read_bytes() for p in paths}
    if any(_stamp(p) != stamps[p] for p in paths) or paths != _paths():
        return {}, {}
    return stamps, sources


try:
    _STAMPS, _SOURCES = _capture()
except OSError:
    _STAMPS, _SOURCES = {}, {}
_SOURCE_NAMES = {os.fspath(p) for p in _STAMPS}
_DRIFT = False


def _membership_current():
    # Match Path.rglob("*.py"): include a matching entry of any type, without
    # descending through symlink directories. Preserve the census before stamps.
    pending = [os.fspath(_PACKAGE)]
    count = 0
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                if entry.name.endswith('.py'):
                    count += 1
                    if entry.path not in _SOURCE_NAMES:
                        return False
                if entry.is_dir(follow_symlinks=False):
                    pending.append(entry.path)
    return count == len(_SOURCE_NAMES)


def release_current():
    # Fail closed even for a subsequently restored file: a lazy import could
    # have executed the intermediate version. A new process gets a fresh view.
    global _DRIFT
    if not _DRIFT:
        try:
            _DRIFT = not _membership_current() or not _STAMPS or any(
                _stamp(path) != stamp for path, stamp in _STAMPS.items())
        except OSError:
            _DRIFT = True
    return not _DRIFT


def _symbols(tree, owner):
    definitions, imports = {}, {}
    for node in tree.body:
        name = getattr(node, 'name', None)
        if name:
            definitions[name] = node
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                for part in ast.walk(target):
                    if isinstance(part, ast.Name):
                        definitions[part.id] = node
        imports.update(_aliases(node, owner) if isinstance(node, (ast.Import, ast.ImportFrom)) else {})
    return definitions, imports


def _aliases(node, owner):
    if isinstance(node, ast.ImportFrom):
        package = '.'.join(['china_stock_sim', *owner.split('/')[:-1]])
        module = resolve_name('.' * node.level + (node.module or ''), package)
        return {a.asname or a.name: module + '.' + a.name for a in node.names}
    if isinstance(node, ast.Import):
        return {a.asname or a.name.split('.')[0]: a.name if a.asname else a.name.split('.')[0]
                for a in node.names}
    return {}


@lru_cache(maxsize=1)
def _sealed_rules():
    """Bind each phase to its verifier, including helpers reached through local imports."""
    groups = ('core', 'members', 'strategy', 'closure')
    verify = 'ledger/backup_verification.py'
    maintenance = 'ledger/maintenance.py'
    sources = {}
    blocks = {phase: {} for phase in groups}

    def module(name):
        if name not in sources:
            tree = ast.parse(rule_bytes(name))
            sources[name] = (tree, *_symbols(tree, name))
        return sources[name]

    def visit(phase, name, key, node, inherited=None):
        identity = (name, key)
        if identity in blocks[phase]:
            return
        blocks[phase][identity] = hashlib.sha256(ast.dump(node).encode()).digest()
        _, definitions, imports = module(name)
        aliases = {**imports, **(inherited or {})}
        parts = list(ast.walk(node))
        for part in parts:
            aliases.update(_aliases(part, name))
        refs = set(aliases.values()) if isinstance(node, ast.Module) else set()
        qualifiers = set()
        for part in parts:
            if isinstance(part, ast.Attribute):
                base, attrs = part, []
                while isinstance(base, ast.Attribute):
                    attrs.append(base.attr)
                    base = base.value
                if isinstance(base, ast.Name) and base.id in aliases:
                    qualifiers.add(id(base))
                    refs.add('.'.join([aliases[base.id], *reversed(attrs)]))
        for part in parts:
            if not isinstance(part, ast.Name) or not isinstance(part.ctx, ast.Load):
                continue
            if part.id in aliases:
                if id(part) not in qualifiers:
                    refs.add(aliases[part.id])
            elif part.id in definitions:
                refs.add('china_stock_sim.' + name[:-3].replace('/', '.') + '.' + part.id)
        # Imported aliases may be rebound without changing the consumer's AST,
        # including standard-library readers with different semantics.
        blocks[phase][identity] = hashlib.sha256(blocks[phase][identity] +
            b'\0'.join(sorted(ref.encode() for ref in refs))).digest()
        for ref in refs:
            if not ref.startswith('china_stock_sim.'):
                continue
            path = ref.removeprefix('china_stock_sim.').split('.')
            # Imported object attributes resolve to their owning top-level definition.
            for end in range(len(path), 0, -1):
                filename = '/'.join(path[:end]) + '.py'
                if filename not in _SOURCES:
                    filename = '/'.join(path[:end]) + '/__init__.py'
                    if filename not in _SOURCES:
                        continue
                # Entry modules have already been partitioned below. Release mappings
                # translate known identities; hashing the mapping would be circular.
                if filename in {verify, maintenance, 'ledger/validator_release.py'}:
                    break
                tree, symbols, _ = module(filename)
                symbol = path[end] if end < len(path) else '*'
                if filename == 'common/validator_sources.py':
                    symbol = '*'
                # Unknown/re-exported symbols retain their entire module and imports.
                target = symbols.get(symbol, tree)
                visit(phase, filename, symbol if target is not tree else '*', target)
                if target is tree:
                    for extra_key, extra in symbols.items():
                        visit(phase, filename, extra_key, extra)
                break

    strategy = {'strategy_integrity', 'IndexRows', '_strategy_integrity'}
    closure = {'ledger_closure', '_restore_closure', '_new_closure', '_add_file',
               '_merge_projection', '_check_graph', 'document_files', '_ledger_closure'}
    members = {'backup_member_layout', '_backup_evidence_layouts'}
    for name in (verify, maintenance):
        tree, _, _ = module(name)
        for node in tree.body:
            fn = getattr(node, 'name', '')
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                continue  # Each consumer follows its actual imported binding.
            if name == maintenance and (isinstance(node, ast.ClassDef) or fn in {'_config_files', '_copy_evidence'}):
                continue
            if fn == '_verify_archive':
                aliases = {}
                for child in node.body:
                    aliases.update(_aliases(child, name))
                for index, child in enumerate(node.body):
                    phase = getattr(child, 'name', '')
                    for owner in ([phase] if phase in groups else groups):
                        visit(owner, name, fn + '/' + (phase or str(index)), child, aliases)
            else:
                owners = (['strategy'] if fn in strategy else ['closure'] if fn in closure
                          else ['members'] if fn in members else groups)
                for owner in owners:
                    visit(owner, name, fn or ast.dump(node), node)
    return {phase: hashlib.sha256(b''.join(
        (name + '/' + key).encode() + b'\0' + checksum
        for (name, key), checksum in sorted(parts.items()))).hexdigest()
        for phase, parts in blocks.items()}


@lru_cache(maxsize=1)
def _installed_digest():
    digest = hashlib.sha256()
    for name, raw in sorted(_SOURCES.items()):
        digest.update(name.encode() + b'\0' + hashlib.sha256(raw).digest())
    return digest.hexdigest()


def installed_identity():
    """Exact captured executable source version, including ledger, market and execution code."""
    require_current()
    return _installed_digest()


def rule_bytes(name):
    """Only the reviewed local backup_links import has two accepted spellings."""
    return normalized_rule_bytes(name, source_bytes(name))


def normalized_rule_bytes(name, raw):
    if name != 'ledger/decision_evidence.py':
        return raw
    joined = b'    from china_stock_sim.ledger.backup_links import identity as link_identity, owned_regular'
    split = (b'    from china_stock_sim.ledger.backup_links import identity as link_identity\n'
             b'    from china_stock_sim.ledger.backup_links import owned_regular')
    if raw.count(joined) != 1:
        return raw
    # A matching string literal or comment must never be rewritten.
    line = raw[:raw.index(joined)].count(b'\n') + 1
    for node in ast.walk(ast.parse(raw)):
        if (isinstance(node, ast.ImportFrom) and node.lineno == line and node.col_offset == 4
                and node.module == 'china_stock_sim.ledger.backup_links' and not node.level
                and [(n.name, n.asname) for n in node.names] ==
                [('identity', 'link_identity'), ('owned_regular', None)]):
            return raw.replace(joined, split)
    return raw


def source_bytes(name):
    if not _SOURCES:
        raise ReleaseChanged('BACKUP_VALIDATOR_RELEASE_CHANGED')
    return _SOURCES[name]


def sealed_rules():
    from china_stock_sim.ledger.validator_release import (
        COMPATIBLE_PHASES,
        LOOKUP_COMPATIBLE_RULES,
        REVIEWED_SEALED_RULES,
    )

    # Only the exact reviewed lookup-only implementation keeps the older phase ID.
    return {phase: REVIEWED_SEALED_RULES[phase] if value == LOOKUP_COMPATIBLE_RULES.get(phase)
            else COMPATIBLE_PHASES.get((phase, value), value) for phase, value in _sealed_rules().items()}


class ReleaseChanged(InterruptedError):
    pass


def require_current():
    if not release_current():
        raise ReleaseChanged('BACKUP_VALIDATOR_RELEASE_CHANGED')
