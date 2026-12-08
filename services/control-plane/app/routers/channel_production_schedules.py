"""Organization-scoped configuration for scheduled Production briefs."""

import uuid
from datetime import UTC, datetime, time, timedelta
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.application.authorize_organization import AuthorizeOrganization
from app.application.channel_production_schedule import next_daily_slot
from app.application.production_intake import durable_production_enabled
from app.core.config import ConfigurationError
from app.core.oidc import VerifiedIdentity
from app.domain.authorization import Permission
from app.infrastructure.database import get_session
from app.infrastructure.membership_repository import SqlAlchemyOrganizationMembershipRepository
from app.infrastructure.models import ChannelProductionSchedule, PublisherConnection
from app.infrastructure.render_job_repository import get_render_job_repository
from app.routers.auth import require_identity
from production.channel_profile import channel_profile_registry
from production.tenant_scope import production_scope

router = APIRouter(tags=["channel-production-schedules"])
SchedulePath = "/organizations/{organization_id}/channel-production-schedules/{profile_id}"
ProfileId = Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{1,128}$")]


class ScheduleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    expected_version: int = Field(ge=0)
    enabled: bool
    timezone: str = Field(min_length=1, max_length=64)
    local_time: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    editorial_direction: str = Field(min_length=10, max_length=1000)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("Select a valid IANA timezone") from exc
        return value


class ScheduleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    profile_id: str
    version: int
    timezone: str
    local_time: str
    editorial_direction: str
    next_run_at: datetime | None
    last_slot_date: str | None
    last_workflow_id: uuid.UUID | None
    attention_code: str | None
    publication_policy: dict | None


class PublicationPolicyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=0)
    enabled: bool
    publisher_connection_id: uuid.UUID | None = None
    expires_at: datetime | None = None


def _authorize(session, identity, organization_id, permission):
    try:
        AuthorizeOrganization(SqlAlchemyOrganizationMembershipRepository(session)).require(
            identity.subject, organization_id, permission, identity.email,
        )
    except PermissionError as exc:
        raise HTTPException(403, "Organization permission denied") from exc


@router.get(SchedulePath, response_model=ScheduleResponse | None)
def get_channel_production_schedule(
    organization_id: uuid.UUID, profile_id: ProfileId,
    identity: VerifiedIdentity = Depends(require_identity), session: Session = Depends(get_session),
):
    _authorize(session, identity, organization_id, Permission.WORKFLOW_VIEW)
    return session.get(ChannelProductionSchedule, (organization_id, profile_id))


@router.put(SchedulePath, response_model=ScheduleResponse)
def save_channel_production_schedule(
    organization_id: uuid.UUID, profile_id: ProfileId, request: ScheduleRequest,
    identity: VerifiedIdentity = Depends(require_identity), session: Session = Depends(get_session),
):
    _authorize(session, identity, organization_id, Permission.WORKFLOW_CREATE)
    if request.enabled:
        from production.remote_render import remote_render_enabled

        if not durable_production_enabled() or not remote_render_enabled():
            raise HTTPException(503, "Channel schedules require the durable queue and remote Windows rendering.")
        try:
            get_render_job_repository(session)
        except ConfigurationError as exc:
            raise HTTPException(503, "Channel schedules require the PostgreSQL render queue.") from exc

    key = (organization_id, profile_id)
    schedule = session.get(ChannelProductionSchedule, key, with_for_update=True)
    if request.expected_version != (schedule.version if schedule else 0):
        raise HTTPException(409, "Channel schedule changed. Reload its current version.")

    with production_scope(str(organization_id), identity.subject):
        profile = channel_profile_registry.get_profile(profile_id)
    if profile.id != profile_id:
        raise HTTPException(404, "Channel profile not found.")
    if request.enabled and profile.target_duration_seconds < 5:
        raise HTTPException(422, "Channel profile must target a video of at least five seconds.")

    now = session.scalar(select(func.clock_timestamp()))
    values = {
        "version": request.expected_version + 1, "updated_by": identity.subject,
        "timezone": request.timezone, "local_time": request.local_time,
        "editorial_direction": request.editorial_direction, "profile_snapshot": profile.model_dump(mode="json"),
        "attention_code": None,
        "next_run_at": next_daily_slot(now, ZoneInfo(request.timezone), time.fromisoformat(request.local_time),
                                      schedule.last_slot_date if schedule else None) if request.enabled else None,
    }
    if schedule is None:
        inserted = session.scalar(insert(ChannelProductionSchedule).values(
            organization_id=organization_id, profile_id=profile_id, **values,
        ).on_conflict_do_nothing().returning(ChannelProductionSchedule.profile_id))
        if not inserted:
            raise HTTPException(409, "Channel schedule changed. Reload its current version.")
        schedule = session.get(ChannelProductionSchedule, key)
    else:
        for field, value in values.items():
            setattr(schedule, field, value)
    response = ScheduleResponse.model_validate(schedule)
    session.commit()
    return response


@router.put(SchedulePath + "/publication-policy", response_model=ScheduleResponse)
def save_channel_publication_policy(
    organization_id: uuid.UUID, profile_id: ProfileId, request: PublicationPolicyRequest,
    identity: VerifiedIdentity = Depends(require_identity), session: Session = Depends(get_session),
):
    _authorize(session, identity, organization_id, Permission.PUBLISH_APPROVE)
    _authorize(session, identity, organization_id, Permission.PUBLISH_EXECUTE)
    schedule = session.get(ChannelProductionSchedule, (organization_id, profile_id), with_for_update=True)
    if schedule is None:
        raise HTTPException(404, "Set up the channel schedule first.")
    version = (schedule.publication_policy or {}).get("version", 0)
    if request.expected_version != version:
        raise HTTPException(409, "Publication policy changed. Reload its current version.")
    policy = {
        "version": version + 1, "enabled": request.enabled,
        "granted_by": identity.subject, "visibility": "unlisted",
    }
    if request.enabled:
        now = session.scalar(select(func.clock_timestamp()))
        if (not request.expires_at or request.expires_at.utcoffset() is None
                or not now < request.expires_at <= now + timedelta(days=7)):
            raise HTTPException(422, "Set a policy expiry within the next seven days.")
        connection = session.scalar(select(PublisherConnection).where(
            PublisherConnection.id == request.publisher_connection_id,
            PublisherConnection.organization_id == organization_id,
            PublisherConnection.provider == "youtube", PublisherConnection.status == "active",
        ))
        if connection is None:
            raise HTTPException(422, "Select an active YouTube connection in this organization.")
        policy.update(
            connection_id=str(connection.id), channel_id=connection.provider_account_id,
            expires_at=request.expires_at.astimezone(UTC).isoformat(),
        )
    schedule.publication_policy = policy
    response = ScheduleResponse.model_validate(schedule)
    session.commit()
    return response
