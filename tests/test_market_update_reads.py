from datetime import datetime, timezone

import pytest

from china_stock_sim.market.repository import CorruptData, MarketRepository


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
