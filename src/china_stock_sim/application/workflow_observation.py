"""Operational observations around whole stages, including expensive prechecks."""

from functools import wraps
from inspect import signature


def stage_outcome(phase, result):
    """Summarize nested public receipts; committing a provisional close is not FINAL."""
    if not isinstance(result, dict):
        return {'state': 'WAITING_DATA' if phase == 'close' else 'COMPLETE'}
    if phase == 'close':
        statement = result.get('statement') or {}
        receipt = result.get('receipt') or {}
        receipt_state = receipt.get('state')
        if receipt_state == 'BUSY':
            return receipt
        if receipt_state not in {'APPLIED', 'ALREADY_APPLIED'}:
            return {'state': receipt_state or 'WAITING_DATA', 'reason': 'CLOSE_RECEIPT_UNCONFIRMED',
                    'receipt_state': receipt_state, 'operation_id': receipt.get('operation_id')}
        written = receipt.get('statement') or {}
        identity = ('account_id', 'session', 'statement_revision')
        matches = all(written.get(key) is not None and written.get(key) == statement.get(key)
                      for key in identity)
        final = matches and all(row.get('accounting_status') == 'COMPLETE' and
                                row.get('valuation_status') == 'FINAL' for row in (written, statement))
        return {'state': 'COMPLETE' if final else 'WAITING_DATA',
                'operation_id': receipt.get('operation_id'), 'commit_id': receipt.get('commit_id'),
                'receipt_state': receipt_state, 'statement_revision': statement.get('statement_revision'),
                'accounting_status': statement.get('accounting_status'),
                'valuation_status': statement.get('valuation_status')}
    if phase in {'entitlements_before', 'entitlements_after'}:
        receipts = [*result.get('registrations', []), *result.get('actions', [])]
        if result.get('tax'):
            receipts.append(result['tax'])
        receipts = [row.get('result') or row for row in receipts]
        states = [row.get('state') for row in receipts]
        for row in receipts:
            if row.get('state') == 'BUSY':
                return row
        if any(state in {'FAILED', 'ERROR', 'INTEGRITY_ERROR', 'INVALID_INPUT'} for state in states):
            return {'state': 'FAILED', 'reason': 'ENTITLEMENT_RECEIPT_FAILED'}
        if result.get('registration_wait') or any(state not in {
                'APPLIED', 'ALREADY_APPLIED', 'NOT_APPLICABLE', 'COMPLETE', 'SKIPPED'} for state in states):
            return {'state': 'WAITING_DATA', 'reason': 'ENTITLEMENTS_PENDING'}
        return {'state': 'COMPLETE'} if states else {'state': 'SKIPPED', 'reason': 'NO_WORK_REQUIRED'}
    if (phase == 'execution' and result.get('state') != 'BUSY'
            and result.get('completion_status') in {'PARTIAL', 'WAITING', 'ERROR'}):
        return {'state': 'FAILED' if result['completion_status'] == 'ERROR' else 'WAITING_DATA',
                'reason': 'EXECUTION_PENDING'}
    return result


def observed(phase):
    def decorate(function):
        parameters = signature(function)

        @wraps(function)
        def call(self, *args, **kwargs):
            values = parameters.bind(self, *args, **kwargs).arguments
            schedule = values.get('schedule') or {}
            return self._observe(values.get('phase', phase),
                lambda: function(self, *args, **kwargs),
                session=values.get('day') or schedule.get('completed_session'),
                target_session=values.get('target') or schedule.get('planning_target'),
                account_id=values.get('account'))
        return call
    return decorate


def delivery_evidence(settings, day, target, now, clock_reports=None):
    from .workflow_delivery_evidence import delivery_evidence as read_evidence
    return read_evidence(settings, day, target, now, clock_reports)
