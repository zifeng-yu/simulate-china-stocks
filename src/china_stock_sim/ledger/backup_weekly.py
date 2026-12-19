"""Weekly bounded full scan and private restore drill for an immutable recovery point."""

import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from time import monotonic

from china_stock_sim.common import validator_sources

from . import backup_link_journal
from . import backup_verification as verify
from .backup_links import VerifiedLinkBatch, owned_regular
from .decision_evidence import (
    rebind_verified_dependencies,
    verification_identity,
    verification_scope,
)
from .kernel import EvidenceChanged, digest, ledger_lock
from .store import readonly_connection


def _rotate(service, selected, protected, verified, progress):
    """Do not touch unsealed, failed, manual, protected or ambiguous points."""
    from china_stock_sim.common.fees import aware_time

    from .backup_checkpoint_links import PendingCheckpointLinks
    from .backup_links import identity
    from .maintenance import file_hash

    def expired():
        return progress.started + progress.elapsed() >= progress.deadline

    base = owned_regular(service.root, "data/backups/ledger")
    candidates = []
    for folder in base.glob("daily-workflow-*"):
        if expired():
            return 0
        if folder.is_symlink() or not re.fullmatch("daily-workflow-[0-9a-f]{64}", folder.name):
            continue
        try:
            capture = service._workflow_backup_capture(folder)
            if (
                not owned_regular(folder, "manifest.json").is_file()
                or (folder / "failure.json").exists()
            ):
                continue
            expected = verified.get(folder.name)
            if not expected:
                continue
            path = owned_regular(folder, "manifest.json")
            if file_hash(path) == expected:
                candidates.append((aware_time(capture["created_at"]), folder))
        except (ValueError, KeyError, OSError, TypeError):
            continue
    removed = 0
    if len(candidates) <= 30:
        return 0
    batch = VerifiedLinkBatch(service.root)
    peers = PendingCheckpointLinks(service.root, selected)
    watched = peers.retention_anchors()
    prefix = "data/backups/ledger/" + selected + "/evidence/"
    for path, stamp in progress.data["guards"].items():
        if expired():
            return 0
        if path.startswith(prefix) and identity(owned_regular(service.root, path))["nlink"] > 1:
            watched[tuple(stamp[:2])] = (path, stamp, progress.expected_hashes.get(path))
    for _, folder in sorted(candidates, reverse=True)[30:]:
        if expired():
            break
        if folder.name == selected or folder.name in protected:
            continue
        _, manifest, info = verify._archive_header(service, folder.name)
        if manifest["state"] != "COMPLETE" or info["sha256"] != verified.get(folder.name):
            continue
        # The host may have slept during the header read. Once admitted, finish
        # the entire point and preserve all verified link transitions on yield.
        if expired() or not validator_sources.release_current():
            break
        batch.remove_backup(folder, file_hash, watched=watched)
        removed += 1
    if batch.records:
        backup_link_journal.append(service.root, batch)
        peers.publish(batch)
        rebind_verified_dependencies(
            service.root, batch.transitions(), journal=backup_link_journal.load(service.root)
        )
    return removed


def drill(service, backup_id, week, budget_seconds, protected, verified):
    if not re.fullmatch(r"\d{4}-W\d{2}", week) or not re.fullmatch(
        "daily-workflow-[a-f0-9]{64}", backup_id
    ):
        raise ValueError("周检标识无效")
    start, wall_started = monotonic(), verify.wall_time()
    deadline = start + budget_seconds
    cursor = "weekly-" + week + "-" + backup_id
    result = {"backup_id": backup_id, "week": week}
    progress = None
    try:
        with (
            ledger_lock(service.root),
            verify._progress_lock(service.root),
            verification_scope(service.root, persist=True),
        ):
            validator_sources.require_current()
            folder, manifest, info = verify._archive_header(service, backup_id)
            binding = {
                "root": str(service.root.resolve()),
                "backup_id": backup_id,
                "manifest_sha256": info["sha256"],
                "manifest_digest": digest(manifest),
                "manifest_identity": info["file_identity"],
                "validator": verification_identity(),
                "rules": validator_sources.sealed_rules(),
            }
            progress = verify.Progress(service.root, cursor, deadline, binding, start, wall_started)
            try:
                # Never accept a daily READY receipt or inherit a whole phase.
                verify._ORIGINALS.clear()
                checked = verify._verify_archive(
                    service, backup_id, folder, manifest, info, progress
                )
                if checked["state"] != "READY":
                    raise ValueError("周检证据不全")
                progress.phase = "restore"
                if progress.elapsed() >= budget_seconds:
                    raise verify.Paused
                with tempfile.TemporaryDirectory(prefix="ledger-drill-") as temp:
                    restored = service.restore_backup(
                        backup_id,
                        Path(temp),
                        deadline=deadline,
                        wall_deadline=wall_started + budget_seconds,
                    )
                    market = bool(manifest["evidence"]["market_snapshots"])
                    expected = "RESTORED_AUDIT_PARTIAL" if market else "RESTORED"
                    if (
                        restored["state"] != expected
                        or restored["market_archive_required"] != market
                    ):
                        raise ValueError("恢复演练不完整")
                    from china_stock_sim.config import load_settings

                    if progress.elapsed() >= budget_seconds:
                        raise verify.Paused
                    database = load_settings(Path(temp)).database
                    with closing(readonly_connection(database)) as db:
                        if (
                            db.execute("PRAGMA integrity_check").fetchall()[0][0] != "ok"
                            or db.execute("PRAGMA foreign_key_check").fetchone()
                        ):
                            raise ValueError("恢复账本完整性检查失败")
                progress._check_guards()
                validator_sources.require_current()
            except (verify.Paused, TimeoutError):
                progress.save()
                return {
                    **result,
                    "state": "WAITING",
                    "reason": "WEEKLY_CHECK_PENDING",
                    "verification_phase": progress.phase,
                    "verification_progress": progress.summary(),
                }
            progress.clear()
            removed = _rotate(service, backup_id, protected, verified, progress)
            return {
                **result,
                "state": "COMPLETE",
                "restored": restored["state"],
                "removed": removed,
                "market_archive_required": market,
                "manifest_sha256": info["sha256"],
                "verification_progress": progress.summary(),
            }
    except (EvidenceChanged, validator_sources.ReleaseChanged, BlockingIOError, InterruptedError):
        return {**result, "state": "WAITING", "reason": "WEEKLY_SOURCE_CHANGED"}
    except verify.InvalidProgress as exc:
        if progress is not None:
            progress.clear()
        else:
            verify._retire_invalid_cursor(service.root, cursor, exc)
        return {**result, "state": "WAITING", "reason": "WEEKLY_CURSOR_RECHECK"}
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, verify.ProgressUnavailable):
        return {**result, "state": "INTEGRITY_ERROR", "reason": "WEEKLY_RESTORE_FAILED"}
