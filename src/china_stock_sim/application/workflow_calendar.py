"""Reuse complete, already validated calendar rows within a workflow application."""

import sqlite3
from datetime import timezone

from china_stock_sim.market.raw_validation import RawValidationScope


class WorkflowCalendar:
    def __init__(self):
        self.saved = None

    @staticmethod
    def _database(path):
        stamps = []
        for member in (path, path.with_name(path.name + '-wal'), path.with_name(path.name + '-journal')):
            if member.is_symlink():
                raise ValueError('calendar database uses an indirect path')
            try:
                stat = member.stat()
                stamps.append((stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
            except FileNotFoundError:
                stamps.append(None)
        return tuple(stamps)

    def rows(self, market, now):
        repo = market.repository
        cutoff = now.astimezone(timezone.utc).isoformat()
        check = RawValidationScope(repo.root)
        try:
            stamp = self._database(repo.path)
            if self.saved is not None:
                previous, future, original, raw, rows = self.saved
                if (original == stamp and previous <= cutoff and (future is None or cutoff < future)
                        and check._unchanged(raw) and self._database(repo.path) == stamp):
                    return rows
            self.saved = None
            with repo.validation_scope() as scope:
                result = market.calendar(knowledge_cutoff=now.isoformat())
                if not result.ready:
                    return []
                rows = result.data
                if len(rows) > 8192:
                    return rows
                references = {row['_provenance']['raw_ref'] for row in rows}
                guards = {}
                for reference in references:
                    entry = scope.lookup(reference)
                    if not entry or not entry.identities:
                        return rows
                    for name, identity in entry.identities.items():
                        if name in guards and guards[name] != identity:
                            return rows
                        guards[name] = identity
                    if len(guards) > 4096:
                        return rows
                with repo.connection() as connection:
                    if connection is None:
                        return rows
                    future, = connection.execute(
                        "SELECT MIN(available_at) FROM observations WHERE kind='calendar' AND available_at>?",
                        (cutoff,)).fetchone()
                if scope._unchanged(guards) and self._database(repo.path) == stamp:
                    self.saved = cutoff, future, stamp, guards, rows
                return rows
        except (KeyError, OSError, TypeError, ValueError, sqlite3.Error):
            self.saved = None
            result = market.calendar(knowledge_cutoff=now.isoformat())
            return result.data if result.ready else []
