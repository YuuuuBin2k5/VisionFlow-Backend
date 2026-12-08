"""Operator-configured application budgets; never modify cloud entitlements."""
import uuid
import json
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError

from app.application.authorize_organization import AuthorizeOrganization
from app.core.oidc import VerifiedIdentity
from app.domain.authorization import Permission
from app.infrastructure.database import get_session
from app.infrastructure.models import ProviderSpendReservation
from app.infrastructure.membership_repository import SqlAlchemyOrganizationMembershipRepository
from app.infrastructure.spend_repository import PostgresSpendRepository
from app.routers.auth import require_identity
from production.spend_policy import BudgetGateError, ModelSpendAllowance

router = APIRouter(tags=['provider-budgets'])
ROOT = '/organizations/{organization_id}/provider-budgets/gemini'


def authorize(db, identity, org, *, edit=False):
    try:
        AuthorizeOrganization(SqlAlchemyOrganizationMembershipRepository(db)).require(identity.subject, org,
            Permission.CREDENTIAL_MANAGE if edit else Permission.WORKFLOW_VIEW, identity.email)
    except PermissionError:
        raise HTTPException(403, 'Organization budget permission denied') from None


class BudgetConfiguration(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_version: int = Field(ge=0, strict=True)
    limit_micro_usd: int = Field(ge=0, le=10**12, strict=True)
    max_inflight: int = Field(ge=1, le=32, strict=True)
    enabled: bool = Field(strict=True)
    allowances: dict[str, ModelSpendAllowance] = Field(min_length=1, max_length=32)


class Reconciliation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    reported_micro_usd: int = Field(ge=0, le=10**12, strict=True)
    confirmed_provider_outcome: Literal[True]
    note: str = Field(min_length=10, max_length=4000)


@router.get(ROOT)
def summary(organization_id: uuid.UUID, identity: VerifiedIdentity = Depends(require_identity), db: Session = Depends(get_session)):
    authorize(db, identity, organization_id)
    return PostgresSpendRepository(db).summary(organization_id)


@router.get(ROOT + '/visual-planning-preview')
def visual_planning_preview(organization_id: uuid.UUID, identity: VerifiedIdentity = Depends(require_identity), db: Session = Depends(get_session)):
    """A read-only authorization-envelope draft, never permission to spend."""
    authorize(db, identity, organization_id)
    from production.provider_routing import gemini_model, gemini_generation_config
    from production.gemini_budget import gemini_execution_enabled
    blockers, estimate, allowance = [], None, None
    model, output_limit = None, None
    try:
        model = gemini_model('visual_planner')
        output_limit = gemini_generation_config('visual_planner', model)['max_output_tokens']
    except (ValueError, TypeError, KeyError):
        blockers.append('MODEL_CONFIG_INVALID')
    try:
        policy = PostgresSpendRepository(db).summary(organization_id)
    except (BudgetGateError, SQLAlchemyError):
        raise HTTPException(503, 'BUDGET_STORAGE_UNAVAILABLE') from None
    remaining = None
    if not policy['configured']:
        blockers.append('BUDGET_POLICY_REQUIRED')
    else:
        remaining = policy['limit_micro_usd'] - policy['held_micro_usd'] - policy['estimated_spend_micro_usd']
        if not policy['enabled']:
            blockers.append('BUDGET_POLICY_DISABLED')
        raw = policy['model_allowances'].get(model)
        if raw is None:
            blockers.append('BUDGET_MODEL_NOT_AUTHORIZED')
        else:
            try:
                allowance = ModelSpendAllowance.model_validate_json(json.dumps(raw))
                if allowance.operation != 'generate_content' or allowance.valid_until <= datetime.now(timezone.utc):
                    blockers.append('BUDGET_ALLOWANCE_EXPIRED_OR_UNSUPPORTED')
                else:
                    estimate = allowance.reservation_micro_usd
                    if output_limit is not None and output_limit > allowance.max_output_tokens:
                        blockers.append('BUDGET_OUTPUT_LIMIT_REQUIRED')
                    if estimate > remaining:
                        blockers.append('BUDGET_EXHAUSTED')
            except ValueError:
                blockers.append('BUDGET_ALLOWANCE_INVALID')
        if policy['active_reservations'] >= policy['max_inflight']:
            blockers.append('BUDGET_CONCURRENCY_EXHAUSTED')
    return {'organization_id': str(organization_id), 'status': 'BLOCKED' if blockers else 'REVIEW_REQUIRED', 'blockers': blockers,
        'live_authorized': False, 'input_revision_bound': False, 'requires_recheck_on_dispatch': True,
        'execution_switch_enabled': gemini_execution_enabled(),
        'operation': 'visual_planning', 'model_requested': model, 'planned_calls': 1,
        'requested_max_output_tokens': output_limit, 'policy_version': policy.get('version'),
        'max_call_estimate_micro_usd': estimate, 'remaining_micro_usd': remaining,
        'held_micro_usd': policy.get('held_micro_usd'), 'recorded_estimate_micro_usd': policy.get('estimated_spend_micro_usd'),
        'pricing_source': allowance.pricing_source if allowance else None,
        'pricing_valid_until': allowance.valid_until if allowance else None,
        'basis': 'CONFIGURED_RATE_ENVELOPE' if estimate is not None else 'UNMEASURED',
        'total_video_cost_micro_usd': None, 'actual_billed_micro_usd': None,
        'excluded_costs': ['tts', 'assets', 'render', 'storage', 'other_provider_operations']}


@router.put(ROOT)
def configure(organization_id: uuid.UUID, payload: BudgetConfiguration, identity: VerifiedIdentity = Depends(require_identity), db: Session = Depends(get_session)):
    authorize(db, identity, organization_id, edit=True)
    repo = PostgresSpendRepository(db)
    try:
        repo.configure(organization_id, **payload.model_dump(exclude={'allowances'}), allowances=payload.allowances, actor=identity.subject)
    except BudgetGateError as exc:
        raise HTTPException(409, exc.code) from None
    return repo.summary(organization_id)


@router.get(ROOT + '/reservations')
def reservations(organization_id: uuid.UUID, state: Literal['RESERVED', 'DISPATCHED', 'RECONCILIATION_REQUIRED', 'SETTLED_ESTIMATE', 'RECONCILED_BY_OPERATOR', 'RELEASED_BEFORE_DISPATCH'] | None = None,
                 limit: int = Query(default=50, ge=1, le=100), identity: VerifiedIdentity = Depends(require_identity), db: Session = Depends(get_session)):
    authorize(db, identity, organization_id, edit=True)
    query = select(ProviderSpendReservation).where(ProviderSpendReservation.organization_id == organization_id)
    if state:
        query = query.where(ProviderSpendReservation.state == state)
    rows = db.scalars(query.order_by(ProviderSpendReservation.created_at.desc(), ProviderSpendReservation.id.desc()).limit(limit)).all()
    return [{'id': row.id, 'state': row.state, 'model_requested': row.model_requested,
        'operation': row.operation, 'reserved_micro_usd': row.reserved_micro_usd, 'estimated_micro_usd': row.estimated_micro_usd,
        'policy_version': row.policy_version, 'usage': row.usage_json, 'execution': row.execution, 'reason': row.reason,
        'created_at': row.created_at} for row in rows]


@router.post(ROOT + '/reservations/{reservation_id}/reconcile')
def reconcile(organization_id: uuid.UUID, reservation_id: uuid.UUID, payload: Reconciliation,
              identity: VerifiedIdentity = Depends(require_identity), db: Session = Depends(get_session)):
    authorize(db, identity, organization_id, edit=True)
    try:
        PostgresSpendRepository(db).transition(organization_id, reservation_id, 'reconcile', estimate=payload.reported_micro_usd,
            actor=identity.subject, note=payload.note)
    except BudgetGateError as exc:
        raise HTTPException(404 if exc.code == 'BUDGET_RESERVATION_NOT_FOUND' else 409, exc.code) from None
    return {'recorded': True, 'basis': 'OPERATOR_REPORTED', 'actual_billed_micro_usd': None}
