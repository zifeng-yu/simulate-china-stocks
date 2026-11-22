"""Reuse fully checked empty recovery work within one automatic invocation."""

from datetime import time
from sqlite3 import Error as SQLiteError


class WorkflowDueReuse:
    def __init__(self, workflow):
        self.workflow = workflow
        self.empty = {}
        self.hits = 0

    @staticmethod
    def _boundary(now, schedule):
        return (now.date(), now.time() >= time(9), now.time() >= time(18, 10),
                schedule['state'], schedule.get('completed_session'),
                schedule.get('planning_target'), tuple(schedule['trading_sessions']))

    def _position(self, account, schedule, checkpoint):
        app = self.workflow
        if app._remaining() <= 0:
            return None
        now = app._now()
        ledger = app.ledger.workflow_due_guard(account)
        market = app.market.statement_changes(checkpoint, knowledge_cutoff=now.isoformat())
        boundary = self._boundary(now, schedule)
        final = app._now()
        if (ledger is None or market is None or final < now
                or self._boundary(final, schedule) != boundary):
            return None
        return boundary, ledger, market

    def invalidate(self, account=None):
        if account is None:
            self.empty.clear()
        else:
            self.empty.pop(account, None)

    def check(self, account, schedule):
        app = self.workflow
        if not (callable(getattr(app.ledger, 'workflow_due_guard', None))
                and callable(getattr(app.market, 'statement_changes', None))
                and callable(getattr(app.market, 'statement_dependencies_unchanged', None))):
            return app._calculate_due(account, schedule)
        previous = self.empty.pop(account, None)
        try:
            position = self._position(account, schedule, previous[2]['token'] if previous else None)
            if (previous and position and position[:2] == previous[:2]
                    and position[2]['changes'] == []
                    and app.market.statement_dependencies_unchanged(previous[3])):
                final = self._position(account, schedule, position[2]['token'])
                if (final and final[:2] == position[:2] and final[2]['changes'] == []
                        and app._remaining() > 0):
                    self.empty[account] = (*final, previous[3])
                    self.hits += 1
                    return []
        except (OSError, SQLiteError, ValueError, KeyError, TypeError, RuntimeError):
            position = None
        if position is None:
            return app._calculate_due(account, schedule)
        checked = {'files': {}, 'complete': False}
        due = app._calculate_due(account, schedule, checked=checked)
        if due or not checked['complete']:
            return due
        try:
            after = self._position(account, schedule, position[2]['token'])
            files = checked['files']
            if (after and after[:2] == position[:2] and after[2]['changes'] == []
                    and app.market.statement_dependencies_unchanged(files)):
                self.empty[account] = (*after, files)
        except (OSError, SQLiteError, ValueError, KeyError, TypeError, RuntimeError):
            pass
        return due
