import pytest

from china_stock_sim.ledger.decision_evidence import document_closure
from china_stock_sim.ledger.evidence import document
from china_stock_sim.ledger.kernel import LedgerError


@pytest.mark.parametrize('keep_root', [True, False])
def test_selective_closure_authenticates_omitted_child(tmp_path, keep_root):
    child = document(tmp_path, 'test', {'value': 'AAA'})
    parent = document(tmp_path, 'test', {'child': child})
    refs = {parent['path']: {parent['content_hash']}}
    full = document_closure(tmp_path, refs)
    keep = {parent['path']} if keep_root else set()
    projected = document_closure(tmp_path, refs, retain_bodies=keep)
    assert projected == {**full, 'bodies': {p: full['bodies'][p] for p in keep}}
    path = tmp_path / child['path']
    path.write_bytes(path.read_bytes().replace(b'AAA', b'BBB'))
    with pytest.raises(LedgerError):
        document_closure(tmp_path, refs, retain_bodies=keep)


@pytest.mark.parametrize('representation', ['shared', 'legacy', 'changed-core', 'changed-ref', 'changed-hash'])
def test_decision_binding_authenticates_compact_and_legacy_archives(tmp_path, representation):
    from china_stock_sim.ledger.strategy_decisions import (
        compact_decision_index,
        decision_identity,
        verify_decision_record,
    )

    identity = decision_identity('S1', '2026-11-18')
    core = document(tmp_path, 'test', {'proposal': {'field': 1}})
    proposal = {'field': 1, 'decision_ref': {'decision_id': identity}}
    original = {'decision_id': identity, 'account_id': 'S1', 'target_session': '2026-11-18',
                'state': 'FROZEN', 'decision_ref': proposal['decision_ref'], 'decision_core': core,
                'proposal': proposal, 'plan_id': 'frozen-plan', 'sequence': 1}
    row = compact_decision_index(original)
    archived = {**row, 'recorded_at': '2026-11-17T20:00:00+08:00', 'action': 'freeze'}
    if representation == 'legacy':
        archived['proposal'] = proposal
    elif representation == 'changed-core':
        archived['decision_core'] = document(tmp_path, 'test', {'proposal': {'field': 2}})
    elif representation == 'changed-ref':
        archived['decision_ref'] = {'decision_id': 'different'}
    elif representation == 'changed-hash':
        archived['proposal'] = {**row['proposal'], 'content_hash': '0' * 64}
    reference = document(tmp_path, 'test', archived)
    row.update(id=identity, document=reference, updated_at=archived['recorded_at'],
               history=[{'sequence': 1, 'state': 'FROZEN', 'recorded_at': archived['recorded_at'],
                         'document': reference}])
    if representation.startswith('changed'):
        with pytest.raises(LedgerError):
            verify_decision_record(tmp_path, row, materialize=False)
    else:
        assert verify_decision_record(tmp_path, row, materialize=False) == row
        assert verify_decision_record(tmp_path, row)['proposal'] == proposal
