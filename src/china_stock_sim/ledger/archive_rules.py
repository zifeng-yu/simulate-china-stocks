"""Source identities for independently resumable units in a captured ledger."""

import ast
import hashlib
from functools import lru_cache
from pathlib import Path

from china_stock_sim.ledger.kernel import digest
from china_stock_sim.ledger.validator_release import (
    PRIOR_ARCHIVE_RULES,
    PRIOR_VALIDATOR,
    REVIEWED_LINK_RULES,
)

# The common readers define what constitutes the same physical or logical input.
COMMON = (
    "config",
    "common/wire",
    "common/evidence_objects",
    "ledger/document_objects",
    "ledger/kernel",
    "ledger/decision_evidence",
    "ledger/backup_links",
    "ledger/schema",
    "ledger/backup_proofs",
    "ledger/archive_rules",
    "ledger/store",
    "market/storage",
    "market/contracts",
    "market/quality",
)
FINANCE = (
    "ledger/strategy_decisions",
    "ledger/plan_storage",
    "ledger/account_policies",
    "common/strategy_transitions",
    "common/policies",
    "common/decisions",
    "common/fees",
    "common/sizing",
    "ledger/evidence",
    "ledger/trading",
    "ledger/queries",
)
PACKAGE = Path(__file__).resolve().parents[1]


def _members(tree, names):
    found = {node.name: node for node in tree.body if hasattr(node, "name")}
    return [ast.dump(found[name], include_attributes=False) for name in names]


@lru_cache(maxsize=1)
def _rules(files):
    from china_stock_sim.common.validator_sources import normalized_rule_bytes

    hashes = {name: hashlib.sha256(normalized_rule_bytes(name + ".py", path.read_bytes())).hexdigest()
              for name, path, *_ in files}
    core = [hashes[name] for name in COMMON]
    # Also bind transitive domain and policy helpers. Future files under these
    # packages join the relevant rule set without a manual allowlist update.
    finance = [
        v
        for k, v in sorted(hashes.items())
        if k.startswith(("common/", "strategies/")) or k in FINANCE or k == "domain"
    ]
    ledger_helpers = [
        v
        for k, v in sorted(hashes.items())
        if k.startswith("ledger/")
        and k
        not in ("ledger/maintenance", "ledger/backup_verification", "ledger/validator_release")
    ]
    core.extend(ledger_helpers)
    verify = ast.parse((PACKAGE / "ledger/backup_verification.py").read_bytes())
    maintenance = ast.parse((PACKAGE / "ledger/maintenance.py").read_bytes())
    shared = _members(
        verify,
        (
            "Progress",
            "_progress_shape",
            "_encoded",
            "_write_checkpoint",
            "_bounded",
            "_projection",
            "_document_projection",
            "_restore_closure",
            "_new_closure",
            "_merge_projection",
            "_add_file",
            "_check_graph",
            "ledger_closure",
            "document_files",
        ),
    )
    # Both original and reference validators depend on the outer iteration and error rules.
    # Only the reference validator reads validate_decision / validate_attempt.
    strategy = _members(verify, ("IndexRows",))
    routine = next(n for n in verify.body if getattr(n, "name", None) == "strategy_integrity")
    original = [
        ast.dump(n)
        for n in routine.body
        if getattr(n, "name", None)
        not in ("validate_decision", "validate_attempt", "selected_policy", "original_hash")
    ]
    binding = ast.dump(routine)
    market = [v for k, v in sorted(hashes.items()) if k.startswith("market/")]
    # Include module-level imports and constants even when only selected routines
    # contribute to a phase. Include the reader that discovers recursive references.
    declarations = [
        ast.dump(n)
        for tree in (verify, maintenance)
        for n in tree.body
        if isinstance(n, (ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign))
    ]
    core.extend(declarations)
    shared += _members(maintenance, ("_references",))
    writers = next(
        n
        for n in maintenance.body
        if any(getattr(x, "name", None) == "_backup_locked" for x in getattr(n, "body", ()))
    )
    inventory = _members(writers, ("_evidence_inventory",))
    copy = _members(writers, ("_backup_locked",)) + _members(
        maintenance, ("_copy_evidence", "_verified_backup_file")
    )
    return {
        "original": digest([core, shared, finance, strategy, original]),
        "binding": digest([core, shared, finance, strategy, binding]),
        "closure": digest([core, shared, finance, inventory]),
        "export": digest([core, market, inventory]),
        "copy": digest([core, copy, hashes["ledger/maintenance"], _members(verify, ("Progress",))]),
    }


def creation_rules():
    names = set(COMMON + FINANCE + ("ledger/backup_verification", "ledger/maintenance"))
    # Evidence export is implemented by the market package, including its adapters.
    names.add("domain")
    for group in ("market", "ledger", "common", "strategies"):
        names.update(
            p.relative_to(PACKAGE).with_suffix("").as_posix()
            for p in (PACKAGE / group).rglob("*.py")
            if p.stem != "validator_release"
        )
    files = []
    for name in sorted(names):
        path = PACKAGE / (name + ".py")
        st = path.stat()
        files.append((name, path, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
    rules = _rules(tuple(files))
    return {name: PRIOR_ARCHIVE_RULES[name] if REVIEWED_LINK_RULES.get(name) == value else value
            for name, value in rules.items()}


def retained_progress(saved, binding):
    """Return a capture-local checkpoint under current rules, or reject it."""
    old = saved["binding"]
    if old == binding:
        return saved, None
    if "backup_id" in binding:
        identity = {"root", "backup_id", "manifest_sha256", "manifest_digest", "manifest_identity"}
        if any(old.get(k) != binding[k] for k in identity):
            raise ValueError("sealed archive changed")
        from china_stock_sim.ledger.validator_release import REVIEWED_SEALED_RULES
        old_rules = old.get("rules")
        if old_rules is None and old.get("validator") == PRIOR_VALIDATOR:
            old_rules = REVIEWED_SEALED_RULES
        if not isinstance(old_rules, dict) or old_rules.keys() != binding["rules"].keys():
            raise ValueError("unknown seal checkpoint")
        equal = {k for k, v in binding["rules"].items() if v == old_rules[k]}
        if equal == set(old_rules):
            return {**saved, "binding": binding}, None
        phases = {"member": "members", "core": "core", "format": "strategy",
                  "binding": "strategy", "original": "strategy", "strategy": "strategy"}
        keep = {key: value for key, value in saved["results"].items()
                if phases.get(key.partition(":")[0]) in equal}
        closure = saved["closure"] if "closure" in equal else None
        return {**saved, "binding": binding, "results": keep, "closure": closure,
                "seal_byte_checks": {}, "completed_units": len(keep)}, "ARCHIVE_RULES_CHANGED"
    if (
        set(binding) != {"rules", "archive", "capture"}
        or set(old) not in ({"validator", "archive", "capture"}, {"rules", "archive", "capture"})
        or old["archive"] != binding["archive"]
        or old["capture"] != binding["capture"]
    ):
        raise ValueError("capture identity changed")
    old_rules = old.get("rules")
    if old_rules is None and old.get("validator") == PRIOR_VALIDATOR:
        old_rules = PRIOR_ARCHIVE_RULES
    if not isinstance(old_rules, dict) or set(old_rules) != set(binding["rules"]):
        raise ValueError("unknown checkpoint validator")
    new_rules = binding["rules"]
    equal = {group for group in new_rules if old_rules.get(group) == new_rules[group]}
    if equal == set(new_rules):
        return {**saved, "binding": binding}, None
    # Legacy strategy keys combine all three kinds under one prefix.
    groups = {
        "strategy": {"original", "binding"},
        "format": {"original"},
        "original": {"original"},
        "binding": {"binding"},
        "export": {"export"},
        "copy": {"copy"},
    }
    keep = {
        key: value
        for key, value in saved["results"].items()
        if groups.get(key.partition(":")[0], set(new_rules)) <= equal
    }
    closure = saved["closure"] if "closure" in equal else None
    units = len(keep)
    if closure is not None:
        units += saved["completed_units"] - len(saved["results"])
    return {
        **saved,
        "binding": binding,
        "results": keep,
        "completed_units": units,
        "closure": closure,
    }, "ARCHIVE_RULES_CHANGED"
