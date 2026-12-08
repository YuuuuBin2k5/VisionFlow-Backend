"""Atomic org-wide authorization holds. Uncertain calls never expire to zero."""
import uuid
import json
from datetime import datetime, timezone

from sqlalchemy import select, text

from app.infrastructure.models import ProviderSpendPolicy, ProviderSpendReservation, ProviderSpendAudit
from production.spend_policy import BudgetGateError, ModelSpendAllowance


class PostgresSpendRepository:
    def __init__(self, session):
        if session.get_bind().dialect.name != 'postgresql':
            raise BudgetGateError('BUDGET_STORAGE_UNAVAILABLE')
        self.db = session

    def _policy(self, org, lock=False):
        query = select(ProviderSpendPolicy).where(ProviderSpendPolicy.organization_id == uuid.UUID(str(org)), ProviderSpendPolicy.provider == 'gemini')
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        return self.db.scalar(query)

    def configure(self, org, *, expected_version, limit_micro_usd, max_inflight, enabled, allowances, actor):
        if (isinstance(limit_micro_usd, bool) or not isinstance(limit_micro_usd, int)
                or isinstance(max_inflight, bool) or not isinstance(max_inflight, int)
                or not 0 <= limit_micro_usd <= 10**12 or not 1 <= max_inflight <= 32 or not actor):
            raise BudgetGateError('BUDGET_POLICY_INVALID')
        parsed = {model: ModelSpendAllowance.model_validate_json(item.model_dump_json()) for model, item in allowances.items()}
        if not parsed or len(parsed) > 32 or any(not name or len(name) > 160 for name in parsed):
            raise BudgetGateError('BUDGET_POLICY_INVALID')
        if any(item.operation == 'generate_content' and any(marker in name.lower()
                for marker in ('image', 'imagen', 'tts', 'live', 'veo', 'audio', 'video')) for name, item in parsed.items()):
            raise BudgetGateError('BUDGET_MODEL_METER_UNSUPPORTED')
        self.db.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))'), {'key': f'gemini-budget:{org}'})
        policy = self._policy(org, True)
        if (policy.version if policy else 0) != expected_version:
            raise BudgetGateError('BUDGET_POLICY_CHANGED')
        if policy and limit_micro_usd < policy.held_micro_usd + policy.estimated_spend_micro_usd:
            raise BudgetGateError('BUDGET_BELOW_COMMITTED')
        if policy is None:
            policy = ProviderSpendPolicy(organization_id=uuid.UUID(str(org)), provider='gemini', version=0)
            self.db.add(policy)
        policy.version += 1
        policy.limit_micro_usd, policy.max_inflight, policy.enabled = limit_micro_usd, max_inflight, enabled
        policy.model_allowances = {name: item.model_dump(mode='json') for name, item in parsed.items()}
        policy.updated_by = actor
        self.db.add(ProviderSpendAudit(organization_id=uuid.UUID(str(org)), actor=actor, action='POLICY_CONFIGURED',
            snapshot={'version': policy.version, 'limit_micro_usd': limit_micro_usd, 'max_inflight': max_inflight,
                      'enabled': enabled, 'allowances': policy.model_allowances}))
        self.db.commit()
        return policy

    def allowance(self, org, model, operation):
        policy = self._policy(org)
        if policy is None or not policy.enabled:
            raise BudgetGateError('BUDGET_POLICY_REQUIRED')
        value = policy.model_allowances.get(model)
        if value is None:
            raise BudgetGateError('BUDGET_MODEL_NOT_AUTHORIZED')
        allowance = ModelSpendAllowance.model_validate_json(json.dumps(value))
        if allowance.operation != operation or allowance.valid_until <= datetime.now(timezone.utc):
            raise BudgetGateError('BUDGET_ALLOWANCE_EXPIRED_OR_UNSUPPORTED')
        return policy.version, allowance

    def reserve(self, org, model, operation, call_key, execution):
        policy = self._policy(org, True)
        version, allowance = self.allowance(org, model, operation)
        existing = self.db.scalar(select(ProviderSpendReservation.id).where(ProviderSpendReservation.organization_id == uuid.UUID(str(org)), ProviderSpendReservation.call_key == call_key))
        if existing:
            raise BudgetGateError('BUDGET_ATTEMPT_ALREADY_RECORDED')
        amount = allowance.reservation_micro_usd
        if policy.active_reservations >= policy.max_inflight:
            raise BudgetGateError('BUDGET_CONCURRENCY_EXHAUSTED')
        if policy.held_micro_usd + policy.estimated_spend_micro_usd + amount > policy.limit_micro_usd:
            raise BudgetGateError('BUDGET_EXHAUSTED')
        record = ProviderSpendReservation(organization_id=uuid.UUID(str(org)), provider='gemini', call_key=call_key,
            model_requested=model, operation=operation, policy_version=version, allowance_snapshot=allowance.model_dump(mode='json'),
            reserved_micro_usd=amount, execution=execution, state='RESERVED')
        policy.held_micro_usd += amount
        policy.active_reservations += 1
        self.db.add(record)
        self.db.commit()
        return record

    def transition(self, org, reservation_id, action, *, estimate=None, usage=None, reason=None, actor=None, note=None):
        # All paths lock policy before reservation, including reconciliation.
        policy = self._policy(org, True)
        record = self.db.scalar(select(ProviderSpendReservation).where(ProviderSpendReservation.id == uuid.UUID(str(reservation_id)),
            ProviderSpendReservation.organization_id == uuid.UUID(str(org))).with_for_update().execution_options(populate_existing=True))
        if policy is None or record is None:
            raise BudgetGateError('BUDGET_RESERVATION_NOT_FOUND')
        if action == 'dispatch':
            if record.state != 'RESERVED':
                raise BudgetGateError('BUDGET_ATTEMPT_ALREADY_RECORDED')
            if not policy.enabled or policy.version != record.policy_version:
                raise BudgetGateError('BUDGET_POLICY_CHANGED')
            if ModelSpendAllowance.model_validate_json(json.dumps(record.allowance_snapshot)).valid_until <= datetime.now(timezone.utc):
                raise BudgetGateError('BUDGET_ALLOWANCE_EXPIRED_OR_UNSUPPORTED')
            record.state = 'DISPATCHED'
        elif action == 'unknown':
            if record.state != 'DISPATCHED':
                raise BudgetGateError('BUDGET_TRANSITION_INVALID')
            record.state, record.reason, record.usage_json = 'RECONCILIATION_REQUIRED', reason, usage
            if reason == 'MODEL_REPORTED_CHANGED':
                policy.enabled = False
        elif action in {'release', 'settle', 'reconcile'}:
            if action == 'release' and record.state != 'RESERVED':
                raise BudgetGateError('BUDGET_TRANSITION_INVALID')
            if action == 'settle' and record.state != 'DISPATCHED':
                raise BudgetGateError('BUDGET_TRANSITION_INVALID')
            if action == 'reconcile' and (record.state not in {'RESERVED', 'DISPATCHED', 'RECONCILIATION_REQUIRED'} or not actor or not note or len(note.strip()) < 10):
                raise BudgetGateError('BUDGET_RECONCILIATION_EVIDENCE_REQUIRED')
            value = 0 if action == 'release' else estimate
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 10**12:
                raise BudgetGateError('BUDGET_USAGE_INVALID')
            policy.held_micro_usd -= record.reserved_micro_usd
            policy.active_reservations -= 1
            policy.estimated_spend_micro_usd += value
            record.estimated_micro_usd, record.usage_json = value, usage
            record.state = {'release': 'RELEASED_BEFORE_DISPATCH', 'settle': 'SETTLED_ESTIMATE', 'reconcile': 'RECONCILED_BY_OPERATOR'}[action]
            record.reason = reason
            if action == 'reconcile':
                record.reconciled_by, record.reconciliation_note = actor, note.strip()
                self.db.add(ProviderSpendAudit(organization_id=uuid.UUID(str(org)), actor=actor, action='RESERVATION_RECONCILED',
                    snapshot={'reservation_id': str(record.id), 'reported_micro_usd': value, 'note': note.strip()}))
            if value > record.reserved_micro_usd:
                policy.enabled = False
                record.reason = 'BUDGET_ESTIMATE_OVERRUN'
        else:
            raise BudgetGateError('BUDGET_TRANSITION_INVALID')
        self.db.commit()
        return record

    def summary(self, org):
        policy = self._policy(org)
        if policy is None:
            return {'configured': False, 'basis': 'NO_POLICY', 'actual_billed_micro_usd': None}
        return {'configured': True, 'version': policy.version, 'enabled': policy.enabled,
            'limit_micro_usd': policy.limit_micro_usd, 'held_micro_usd': policy.held_micro_usd,
            'estimated_spend_micro_usd': policy.estimated_spend_micro_usd,
            'active_reservations': policy.active_reservations, 'max_inflight': policy.max_inflight,
            'model_allowances': policy.model_allowances, 'basis': 'CONFIGURED_RATE_ESTIMATE', 'actual_billed_micro_usd': None}
