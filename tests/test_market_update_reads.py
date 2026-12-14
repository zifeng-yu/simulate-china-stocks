from datetime import datetime, timezone

import pytest

from china_stock_sim.market.repository import QUERY_INDEXES, CorruptData, MarketRepository


def test_security_freshness_validates_the_same_latest_visible_facts(tmp_path):
    repo = MarketRepository(tmp_path)
    cutoff = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)
    assert repo.security_freshness(cutoff) == (None, set())
    def put(name, stamp):
        record = {'code': 'SH600000', 'date': '2026-11-01', 'name': name}
        return repo.put('security', [record], {'provider': 'fixture',
            'fetched_at': stamp, 'rows': [record]})[0]
    first = put('first', cutoff.isoformat())
    chosen = put('second', cutoff.isoformat())
    put('future', '2026-11-19T12:00:00+00:00')
    with repo.connection(write=True) as db:
        db.execute("UPDATE observations SET checksum='broken' WHERE id=?", (first,))
    expected = repo.select('security', cutoff=cutoff, verify=False)
    assert [row['id'] for row in expected] == [chosen]
    assert repo.security_freshness(cutoff) == ('2026-11-18', {expected[0]['raw_ref']})
    with repo.connection(write=True) as db:
        db.execute("UPDATE observations SET checksum='broken' WHERE id=?", (chosen,))
    with pytest.raises(CorruptData):
        repo.security_freshness(cutoff)


def test_request_state_reads_by_primary_key_and_preserves_legacy_fields(tmp_path):
    repo = MarketRepository(tmp_path)
    assert repo.request_state('missing') == {}
    assert not repo.path.exists()
    previous = {'state': 'PAUSED', 'attempts': 7, 'server_retry_at': '2026-11-19T12:00:00+08:00'}
    repo.save_state('requests', 'one', previous)
    assert repo.request_state('one') == repo.states('requests')['one'] == previous
    assert repo.request_state('missing') == {}


def test_optional_query_indexes_preserve_request_order_and_facts(tmp_path):
    from china_stock_sim.market.repository import install_query_indexes

    repo = MarketRepository(tmp_path)
    assert install_query_indexes(repo) == {"state": "NOT_FOUND"}
    for key, state in [("b", "PAUSED"), ("a", "OK"), ("c", "FAILED")]:
        repo.save_state("requests", key, {"state": state, "attempts": 1})
    cutoff = "2026-11-18T12:00:00+00:00"
    for label, when in [("original", cutoff), ("same time", cutoff),
                        ("future", "2026-11-19T12:00:00+00:00")]:
        row = {"code": "SH600000", "date": "2026-11-18", "name": label}
        repo.put("security", [row], {"provider": "fixture", "fetched_at": when, "rows": [row]})
    expected = repo.select("security", cutoff=cutoff, latest=False)
    assert len(expected) == 2
    with repo.connection(write=True) as db:
        for name in QUERY_INDEXES:
            db.execute(f"DROP INDEX {name}")
    repo.save_state("jobs", "next-day", {"state": "READY"})
    with repo.connection() as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name LIKE 'market_%'").fetchone()
    for expected_state in ["APPLIED", "ALREADY_APPLIED"]:
        assert install_query_indexes(repo)["state"] == expected_state
        assert repo.select("security", cutoff=cutoff, latest=False) == expected
        assert [r["payload"]["name"] for r in repo.select("security", cutoff=cutoff)] == ["same time"]
        assert list(repo.states("requests", statuses=("FAILED", "PAUSED"))) == ["b", "c"]
        assert len(repo.states("requests")) == 3


def test_query_index_installation_rolls_back_on_definition_conflict(tmp_path):
    from china_stock_sim.market.repository import install_query_indexes

    repo = MarketRepository(tmp_path)
    repo.save_state("jobs", "kept", {"state": "RUNNING"})
    with repo.connection(write=True) as db:
        for name in QUERY_INDEXES:
            db.execute(f"DROP INDEX {name}")
        db.execute("CREATE INDEX market_job_state ON jobs(job_id)")
    with pytest.raises(CorruptData):
        install_query_indexes(repo)
    with repo.connection() as db:
        rows = db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'market_%'")
        assert [row[0] for row in rows] == ["market_job_state"]
    assert repo.states("jobs") == {"kept": {"state": "RUNNING"}}


def test_fresh_market_store_has_all_indexes_and_failed_creation_is_atomic(tmp_path, monkeypatch):
    repo = MarketRepository(tmp_path)
    with repo.connection() as missing:
        assert missing is None and not repo.path.exists()
    from china_stock_sim.market import repository
    def interrupt(db):
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='jobs'").fetchone()
        raise RuntimeError("interrupted creation")
    with monkeypatch.context() as patch:
        patch.setattr(repository, "_install_query_indexes", interrupt)
        with pytest.raises(RuntimeError), repo.connection(write=True):
            pytest.fail("the failed initialization exposed a partial store")
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(repo.path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
        assert not db.execute("SELECT 1 FROM sqlite_master").fetchone()
    with repo.connection(write=True) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        for name, definition in QUERY_INDEXES.items():
            assert db.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()[0] == (
                f"CREATE INDEX {name} {definition}")
    from china_stock_sim.market.repository import install_query_indexes
    assert install_query_indexes(repo) == {"state": "ALREADY_APPLIED", "installed": []}
