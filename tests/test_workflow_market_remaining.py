from china_stock_sim.application.workflow import _remaining_requests_key


def test_progress_tracks_remaining_market_requests_only():
    first = {"source": "baostock", "adapter": "1", "query": "history", "params": {"code": "SH600519"},
             "kind": "BUDGET_PAUSED", "reason": "SLICE_TOO_SHORT", "required_seconds": 5.267466062505264}
    other = {**first, "params": {"code": "SH601138"}}
    token = _remaining_requests_key([first, other])
    assert token == _remaining_requests_key([other, first, {**first, "required_seconds": 6.1145810634916415}])
    assert token != _remaining_requests_key([other])
    assert _remaining_requests_key([]) is None
    assert _remaining_requests_key([{"source": "unknown"}]) is None


def exercise_market_receipt(settings, job):
    """Replay the actual collection and journal boundaries without sending provider requests."""
    import json
    from datetime import datetime
    from pathlib import Path
    from time import monotonic
    from types import SimpleNamespace

    from china_stock_sim.application.workflow import WorkflowApplication, compact
    from china_stock_sim.common.wire import to_wire

    day, target = '2026-12-03', '2026-12-04'
    now = datetime.fromisoformat('2026-12-03T21:21:02+08:00')
    settings.raw['market']['enabled'] = True
    preparation = Path(__file__).resolve().parents[1] / 'configs/preparation.toml'
    (settings.root / 'configs/preparation.toml').write_bytes(preparation.read_bytes())
    selection = SimpleNamespace(ready=True, state='READY', observation_ids=(),
                                data={'selected': [{'code': 'SZ000333'}]})
    selection.as_dict = lambda: {'state': 'READY'}
    market = SimpleNamespace(pool=lambda *args, **kwargs: selection,
                             update=lambda *args, **kwargs: job)
    ledger = SimpleNamespace(revision_state=lambda account: {})
    app = WorkflowApplication(settings, market=market, ledger=ledger, clock=lambda: now, test_mode=True)
    app.scheduled = app.observing = True
    app.run_id = 'measured-market-budget'
    app.deadline = monotonic() + 180
    app.journal.start(app.run_id, now=now)
    result = app._collect(day, [], target, download=True)
    wire_result = to_wire(result)
    summary = compact(result)
    app.journal.finish(app.run_id, now=now, state='PARTIAL', result=summary)
    return wire_result, json.loads(app.journal.path.read_text()), app.steps


def test_measured_budget_reaches_step_task_phase_finish_and_return(settings):
    reasons = [
        {'kind': 'BUDGET_PAUSED', 'reason': why, 'required_seconds': seconds,
         'query': 'dividends', 'source': 'baostock', 'adapter': '1',
         'params': {'code': code, 'year': 2026}}
        for why, seconds, code in [('SLICE_TOO_SHORT', 1.2590825312508969, 'SZ000333'),
                                   ('BUDGET_PAUSED', 1.0, 'SH601988')]]
    counts = {'dispatched': 82, 'succeeded': 82, 'failed': 0, 'budget_paused': 2}
    job = {'state': 'PARTIAL', 'requests_this_run': 82, 'request_counts': counts, 'issues': reasons}
    returned, journal, steps = exercise_market_receipt(settings, job)
    task = journal['tasks'][steps[0]['step']]
    run = journal['runs']['measured-market-budget']
    attempt = run['attempts'][0]
    for receipt in (returned, task['result'], attempt['steps'][-1]['result'],
                    attempt['phases'][-1]['result'], run['result'], steps[-1]):
        assert receipt['request_counts'] == counts
        assert receipt['progress_key'] == _remaining_requests_key(reasons)
        assert [x['required_seconds'] for x in receipt['reasons']] == ['1.2590825312508969', '1.0']
        assert receipt['reasons'][0]['params'] == reasons[0]['params']
    assert returned['collection']['issues'] == returned['reasons']
    assert type(job['issues'][0]['required_seconds']) is float


def test_wire_rejects_unknown_financial_float_in_measured_issue():
    import pytest

    from china_stock_sim.application.workflow_data import _collection_diagnostics
    from china_stock_sim.common.fees import ExecutionSupportError
    from china_stock_sim.common.wire import to_wire

    issue = {'kind': 'BUDGET_PAUSED', 'reason': 'SLICE_TOO_SHORT', 'required_seconds': 1.1}
    with pytest.raises(ExecutionSupportError):
        to_wire(_collection_diagnostics({'issues': [{**issue, 'amount': 0.1}]}))
    for duration in (float('nan'), float('inf'), -1.0):
        with pytest.raises(ValueError):
            _collection_diagnostics({'issues': [{**issue, 'required_seconds': duration}]})
