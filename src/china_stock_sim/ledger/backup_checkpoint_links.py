"""Carry verified link changes to pending creation checkpoints under the ledger writer lock."""

import json
import re

from china_stock_sim.ledger import backup_verification as verification
from china_stock_sim.ledger.backup_links import identity, owned_regular
from china_stock_sim.ledger.kernel import digest
from china_stock_sim.runtime.recording import emit_event


def _file_descriptions(saved, backup_id):
    closure = saved['closure']
    if closure is not None:
        for path, item in closure['files'].items():
            yield path, item
    for key, result in saved['results'].items():
        if key.startswith('copy:'):
            yield 'data/backups/ledger/' + backup_id + '/evidence/' + result['path'], result
        elif key.startswith('export:'):
            for item in result['files']:
                if 'file_identity' in item:
                    yield item['path'], item


def _rebind(root, saved, backup_id, batch):
    guards = saved['guards']
    # Group by exact old stamp. Multiple archive paths can name one inode.
    inodes = {tuple(v[:2]) for v in guards.values()}
    records = {tuple(row['old']['stamp']): row for row in batch.transitions(inodes=inodes)}
    if not records:
        return 0
    replacements = {}
    for path, old in guards.items():
        row = records.get(tuple(old))
        if row and identity(owned_regular(root, path)) == row['new']:
            replacements[path] = row
    if not replacements:
        return 0
    descriptions = []
    for path, item in _file_descriptions(saved, backup_id):
        if path not in replacements:
            continue
        row = replacements[path]
        if item['sha256'] != row['sha256'] or item['file_identity'] not in (row['old']['stamp'], row['new']['stamp']):
            # Leave this guard cold; never adopt a stamp over a different digest.
            del replacements[path]
        else:
            descriptions.append((path, item))
    for path, item in descriptions:
        if path in replacements:
            item['file_identity'] = replacements[path]['new']['stamp']
    for path, row in replacements.items():
        guards[path] = row['new']['stamp']
    return len(replacements)


class PendingCheckpointLinks:
    def __init__(self, root, writer_id):
        self.root = root
        self.writer_id = writer_id
        self.checkpoints = None
        self.stats = {'checkpoints': 0, 'guards': 0, 'skipped': 0}

    def _load(self):
        if self.checkpoints is not None:
            return self.checkpoints
        self.checkpoints = []
        remaining = verification.MAX_PROGRESS_CLEANUP_BYTES
        base = owned_regular(self.root, 'data/backups/ledger')
        # Only open unfinished workflow captures with an actual creation cursor.
        for folder in sorted(base.glob('daily-workflow-*')):
            bid = folder.name
            if (bid == self.writer_id or not re.fullmatch(r'daily-workflow-[0-9a-f]{64}', bid)
                    or folder.is_symlink() or (folder/'manifest.json').exists()
                    or (folder/'failure.json').exists()):
                continue
            name = 'create-' + bid
            try:
                path = verification._progress_path(self.root, name)
                if not path.exists():
                    continue
                before = verification._stat_guard(path.lstat())
                if len(self.checkpoints) >= verification.MAX_PROGRESS_CLEANUP_FILES or before[3] > remaining:
                    self.stats['skipped'] += 1
                    continue
                remaining -= before[3]
                raw = verification._read_progress(self.root, name)
                if raw is None or verification._stat_guard(path.lstat()) != before:
                    continue
                value = json.loads(raw)
                page_bytes = value.get('manifest', {}).get('page_bytes', 0)
                if type(page_bytes) is not int or not 0 <= page_bytes <= remaining:
                    self.stats['skipped'] += 1
                    continue
                tally = {'read_bytes': 0}
                try:
                    saved = verification._checkpoint_data(path, raw, byte_budget=remaining, read_tally=tally)
                finally:
                    remaining -= tally['read_bytes']
                verification._bounded(saved)
                capture = json.loads(owned_regular(folder, 'capture.json').read_bytes())
                binding = saved['binding']
                if (set(binding) not in ({'archive', 'rules', 'capture'}, {'archive', 'validator', 'capture'})
                        or not isinstance(saved['results'], dict) or not isinstance(saved['guards'], dict)
                        or saved['schema'] != verification.PROGRESS_SCHEMA
                        or capture['backup_id'] != bid or binding.get('archive') != bid
                        or binding.get('capture') != digest(capture)
                        or type(saved['completed_units']) is not int
                        or not 0 <= saved['completed_units'] <= verification.MAX_PROGRESS_UNITS):
                    raise ValueError('invalid creation checkpoint')
                verification._progress_shape(saved)
                self.checkpoints.append((bid, path, before, saved))
            except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, verification.ProgressUnavailable):
                self.stats['skipped'] += 1
        return self.checkpoints

    def retention_anchors(self, copied_evidence=()):
        # The sealing archive survives daily retention. Members copied in an
        # earlier slice have a verified guard but are absent from today's batch.
        watched = {}
        for item in copied_evidence:
            guard = item['verified_guard']
            if guard['nlink'] > 1:
                stamp = guard['stamp']
                path = 'data/backups/ledger/' + self.writer_id + '/evidence/' + item['path']
                watched[tuple(stamp[:2])] = (path, stamp, item['sha256'])
        try:
            checkpoints = self._load()
        except (ValueError, OSError, verification.ProgressUnavailable):
            self.stats['skipped'] += 1
            return watched
        for bid, _, _, saved in checkpoints:
            files = {path: item for path, item in _file_descriptions(saved, bid)}
            for path, stamp in saved['guards'].items():
                if not path.startswith('data/backups/'):
                    item = files.get(path, {})
                    expected = item.get('sha256') if item.get('file_identity') == stamp else None
                    watched.setdefault(tuple(stamp[:2]), (path, stamp, expected))
        return watched

    def update_writer(self, progress, batch):
        if progress is not None and batch.records:
            _rebind(self.root, progress.data, self.writer_id, batch)

    def publish(self, batch):
        if not batch.records:
            return self.stats
        for bid, path, before, saved in self._load():
            try:
                count = _rebind(self.root, saved, bid, batch)
                if count:
                    def unchanged():
                        if verification._stat_guard(path.lstat()) != before:
                            raise verification.ProgressUnavailable('BACKUP_PROGRESS_UNAVAILABLE')
                    verification._write_checkpoint(path, saved, unchanged)
                    self.stats['checkpoints'] += 1
                    self.stats['guards'] += count
                    emit_event('backup.checkpoint_links', backup_id=bid, cache_hits=count,
                               reason='VERIFIED_LINK_TRANSITIONS')
            except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, verification.ProgressUnavailable):
                self.stats['skipped'] += 1
        return self.stats
