"""Runtime diagnostics cannot authorize a freeze or consume its available commit time."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from execution_fixtures import FIRST, execution_book, proposal

from china_stock_sim.application.execution import ExecutionApplication
from china_stock_sim.common.wire import to_wire
from china_stock_sim.runtime import recording

assert execution_book


def observed_freeze(book, *, options=None):
    service = ExecutionApplication(book.settings, ledger=book, market=book.market, clock=book._now, test_mode=True)
    requested = proposal(book)
    return recording.run_observed(book.root, 'workflow', lambda: recording.stage('strategy.freeze',
        lambda: service.freeze(requested, operation_id='observed', summary=True), account_id='LLM'),
        options=options)


def rows(root):
    path, = (root/'logs/runtime').glob('*/*.jsonl')
    return [json.loads(line) for line in path.read_bytes().splitlines()]


@pytest.mark.parametrize('detailed', [True, False])
def test_one_postcommit_sync_and_two_durable_invocation_boundaries(execution_book, monkeypatch, detailed):
    book = execution_book
    points = []
    sync = os.fsync
    def count(fd):
        recorder = recording._CURRENT.get()
        if recorder is not None and fd == recorder.fd:
            points.append(book.get_plan_header('LLM', target_session=FIRST) is not None)
        sync(fd)
    monkeypatch.setattr(os, 'fsync', count)
    result = observed_freeze(book, options={'detailed_diagnostics': detailed})
    assert result['state'] == 'APPLIED' and points == [False, True, True]
    log = rows(book.root)
    assert log[0]['event'] == 'START' and log[-1]['event'] == 'END'
    assert [row['sequence'] for row in log] == list(range(1, len(log)+1))
    assert any(row.get('kind') == 'execution.freeze_profile' for row in log) is detailed
    assert all(row.get('stage') != 'strategy.freeze' or 'stage_id' in row for row in log)
    assert not log[-1]['dropped_events']
    index = json.loads((book.root/'data/state/runtime-observation/workflow.json').read_text())
    item, = index['items']
    assert item['id'] == log[0]['invocation_id']
    assert item['start'] == log[0]['recorded_at'] and item['end'] == log[-1]['recorded_at']


def test_partial_log_write_preserves_complete_lines_and_booked_plan(execution_book, monkeypatch):
    book = execution_book
    original = os.write
    state = 'normal'
    def broken(fd, data):
        nonlocal state
        recorder = recording._CURRENT.get()
        if recorder is not None and fd == recorder.fd:
            if state == 'short':
                state = 'recovered'
                raise OSError('isolated diagnostic write failure')
            if state == 'normal' and bytes(data).count(b'\n') > 1:
                state = 'short'
                return original(fd, data[:bytes(data).index(b'\n')+6])
        return original(fd, data)
    monkeypatch.setattr(os, 'write', broken)
    assert observed_freeze(book)['state'] == 'APPLIED'
    assert state == 'recovered' and book.get_plan_header('LLM', target_session=FIRST)
    log = rows(book.root)
    assert [row['event'] for row in log] == ['START','STAGE_START','END']
    assert log[-1]['dropped_events'] > 0
    assert log[-1]['sequence'] > log[1]['sequence'] + 1


def test_process_exit_after_commit_leaves_only_start_and_real_financial_record(execution_book, tmp_path):
    book = execution_book
    request = tmp_path/'isolated-proposal.json'
    request.write_text(json.dumps(to_wire(proposal(book))))
    program = """
import json, os, sys
from datetime import datetime
from pathlib import Path
from china_stock_sim.application.execution import ExecutionApplication
from china_stock_sim.config import load_settings
from china_stock_sim.ledger import LedgerService
from china_stock_sim.market.service import MarketDataService
from china_stock_sim.runtime import recording
root=Path(sys.argv[1])
clock=lambda:datetime.fromisoformat(sys.argv[3])
settings=load_settings(root)
market=MarketDataService(root)
book=LedgerService(settings,market=market,clock=clock,test_mode=True)
service=ExecutionApplication(settings,ledger=book,market=market,clock=clock,test_mode=True)
def stop():
    result=service.freeze(json.loads(Path(sys.argv[2]).read_text()),operation_id='child',summary=True)
    os._exit(47 if result['state']=='APPLIED' else 48)
recording.run_observed(root,'workflow',lambda:recording.stage('strategy.freeze',stop,account_id='LLM'))
"""
    child = subprocess.run([sys.executable,'-B','-c',program,str(book.root),str(request),book._now().isoformat()],
                           check=False,timeout=20,env={**os.environ,'PYTHONPATH':str(Path(recording.__file__).resolve().parents[2])})
    assert child.returncode == 47
    assert [row['event'] for row in rows(book.root)] == ['START']
    assert book.get_plan_header('LLM', target_session=FIRST)
    assert not book.revision_state('LLM').get('pending_freeze')


@pytest.mark.parametrize('delay_seconds', [90, 120])
def test_slow_diagnostic_flush_cannot_expire_a_booked_plan(execution_book, monkeypatch, delay_seconds):
    from datetime import datetime, timedelta
    book = execution_book
    book.test_now[0] = datetime.fromisoformat(FIRST+'T08:58:40+08:00')
    original = recording._Recorder._append
    injected = []
    def delayed(recorder, data):
        if data.count(b'\n') > 1:
            assert book.get_plan_header('LLM', target_session=FIRST)
            book.test_now[0] += timedelta(seconds=delay_seconds)
            injected.append(delay_seconds)
        return original(recorder, data)
    monkeypatch.setattr(recording._Recorder, '_append', delayed)
    result = observed_freeze(book)
    assert result['state'] == 'APPLIED' and injected == [delay_seconds]
    assert datetime.fromisoformat(result['confirmed_at']) < datetime.fromisoformat(FIRST+'T09:00:00+08:00')
    assert book.test_now[0] >= datetime.fromisoformat(FIRST+'T09:00:00+08:00')
    assert book.no_plan_status('LLM', FIRST) is None
