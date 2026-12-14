"""The lightweight monitor supports both the legacy and compact ledger layouts."""

import json
import sqlite3
from contextlib import closing

import pytest

from china_stock_sim.ledger.kernel import Transaction
from china_stock_sim.ledger.monitoring import read_runtime_facts
from china_stock_sim.ledger.store import initialize


@pytest.mark.parametrize('version', [3, 4])
def test_monitor_supports_schema3_and_schema4_without_writing(settings, version):
    initialize(settings, recorded_at='2026-11-03T12:00:00+08:00')
    with sqlite3.connect(settings.database) as db:
        db.execute(f'PRAGMA user_version={version}')
    before = settings.database.read_bytes()
    result = read_runtime_facts(settings, ['2026-11-02'])
    assert result['state'] == 'READY' and result['schema_version'] == version
    assert len(result['accounts']) == 3
    assert settings.database.read_bytes() == before


@pytest.mark.parametrize('version', [3, 4])
def test_targeted_reads_use_session_indexes_and_keep_legacy_results(settings, version, monkeypatch):
    now = '2026-11-03T12:00:00+08:00'
    initialize(settings, recorded_at=now)
    days = ['2026-11-02', '2026-11-03', '2026-11-04']
    with closing(sqlite3.connect(settings.database)) as db, db:
        db.execute(f'PRAGMA user_version={version}')
        for i, (day, revision) in enumerate([(days[1], 1), (days[0], 3), (days[0], 1)]):
            db.execute('INSERT INTO daily_nav VALUES (?,?,?)', (str(i), 'S1', json.dumps({
                'session': day, 'statement_revision': revision, 'audit': 'x' * 65536})))
    observed = []
    connect = sqlite3.connect

    class Probe(sqlite3.Connection):
        def execute(self, sql, args=()):
            if 'FROM daily_nav' in sql or 'FROM plans' in sql:
                observed.append(' '.join(row[-1] for row in super().execute(
                    'EXPLAIN QUERY PLAN ' + sql, args)))
            return super().execute(sql, args)

    def check():
        before = settings.database.read_bytes()
        facts = read_runtime_facts(settings, days)
        assert facts['state'] == 'READY'
        sessions = next(a['sessions'] for a in facts['accounts'] if a['account_id'] == 'S1')
        assert sessions[days[0]]['statement']['statement_revision'] == 3
        assert sessions[days[2]]['statement'] is None
        with closing(sqlite3.connect(settings.database)) as db:
            db.row_factory = sqlite3.Row
            tx = Transaction(db, 'S1', now)
            by_day = tx.select('daily_nav', fields=('id',), equals={'session': days[0]})
            assert by_day == [{'id': '1'}, {'id': '2'}]
            assert tx.select('plans', fields=('id',), in_values={'target_session': days}) == []
        assert settings.database.read_bytes() == before
        return facts

    monkeypatch.setattr(sqlite3, 'connect', lambda *a, **kw: connect(*a, **kw, factory=Probe))
    indexed = check()
    assert len(observed) == 2 * len(indexed['accounts']) * len(days) + 2
    for plan in observed:
        assert 'one_statement_revision' in plan or 'one_plan_per_session' in plan
    assert not any('TEMP B-TREE' in plan for plan in observed[:-2])
    with closing(connect(settings.database)) as db, db:
        db.execute('DROP INDEX one_statement_revision')
        db.execute('DROP INDEX one_plan_per_session')
    assert check() == indexed
