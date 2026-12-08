"""Daily editorial cadence, committed alongside the shared Production intake."""

import asyncio
import logging
import uuid
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.application.authorize_organization import AuthorizeOrganization
from app.application.production_intake import stage_production_run
from app.domain.authorization import Permission
from app.infrastructure.database import get_engine
from app.infrastructure.membership_repository import SqlAlchemyOrganizationMembershipRepository
from app.infrastructure.models import ChannelProductionSchedule
from app.infrastructure.production_workflow_repository import SqlAlchemyProductionWorkflowRepository
from production.channel_profile import ChannelProfile
from production.contracts import AutoVideoRequest, ProductionFormat, RunEnvironment
from production.tenant_scope import production_scope

logger = logging.getLogger(__name__)
CATCH_UP_WINDOW = timedelta(hours=2)


def next_daily_slot(after: datetime, zone: ZoneInfo, wall_time: time, last_slot_date: str | None = None) -> datetime:
    day = after.astimezone(zone).date()
    if last_slot_date:
        day = max(day, date.fromisoformat(last_slot_date) + timedelta(days=1))
    while True:
        wall = datetime.combine(day, wall_time)
        candidate = wall.replace(tzinfo=zone, fold=0).astimezone(UTC)
        if candidate > after and candidate.astimezone(zone).replace(tzinfo=None) == wall:
            return candidate
        day += timedelta(days=1)


def dispatch_due_channel_schedule(session: Session) -> bool:
    """Claim one due slot and write an AUTO workflow without calling providers."""
    now = session.scalar(select(func.clock_timestamp()))
    schedule = session.scalar(
        select(ChannelProductionSchedule)
        .where(ChannelProductionSchedule.next_run_at <= now)
        .order_by(ChannelProductionSchedule.next_run_at, ChannelProductionSchedule.organization_id,
                  ChannelProductionSchedule.profile_id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if schedule is None:
        return False
    zone = ZoneInfo(schedule.timezone)
    wall_time = time.fromisoformat(schedule.local_time)
    # Recover the most recent eligible slot when there were several days of downtime.
    slot_at = next_daily_slot(now - CATCH_UP_WINDOW - timedelta(microseconds=1), zone, wall_time, schedule.last_slot_date)
    if not schedule.next_run_at <= slot_at <= now:
        schedule.next_run_at = next_daily_slot(now, zone, wall_time, schedule.last_slot_date)
        schedule.attention_code = "SLOT_EXPIRED"
        session.commit()
        return True

    try:
        AuthorizeOrganization(SqlAlchemyOrganizationMembershipRepository(session)).require(
            schedule.updated_by, schedule.organization_id, Permission.WORKFLOW_CREATE,
        )
    except PermissionError:
        schedule.next_run_at = None
        schedule.attention_code = "CREATE_PERMISSION_REQUIRED"
        session.commit()
        return True

    slot_date = slot_at.astimezone(zone).date().isoformat()
    repository = SqlAlchemyProductionWorkflowRepository(session)
    prior_attention = (
        repository.scheduled_work_attention_code(schedule.organization_id, schedule.last_workflow_id)
        if schedule.last_workflow_id else None
    )
    if prior_attention:
        # Avoid starting another paid planning run while the prior run still needs
        # dispatch recovery or a local Windows render worker.
        schedule.next_run_at = next_daily_slot(now, zone, wall_time, schedule.last_slot_date)
        schedule.attention_code = prior_attention
        session.commit()
        return True
    prior = None
    if schedule.last_workflow_id:
        prior = repository.get_snapshot(schedule.organization_id, schedule.last_workflow_id)
    recent_angles = repository.recent_scheduled_angles(schedule.organization_id, schedule.profile_id)
    if prior and prior.story_plan and prior.story_plan.angle not in recent_angles:
        recent_angles.insert(0, prior.story_plan.angle)
    recent_angles = list(dict.fromkeys(angle.strip() for angle in recent_angles if angle.strip()))[:7]
    with production_scope(str(schedule.organization_id), schedule.updated_by):
        # The snapshot stays stable even if another replica loads a newer profile later.
        profile = ChannelProfile.model_validate(schedule.profile_snapshot)
        instruction = (
            f"Develop one original short-video idea for {profile.channel_name}. "
            f"Editorial direction: {schedule.editorial_direction}. "
            "Propose distinct angles, then select a focused idea with a clear audience promise. "
            "Distinguish source-backed claims from ideas needing verification."
        )
        request = AutoVideoRequest(
            request_id="scheduled",
            instruction=instruction,
            format=ProductionFormat.SHORT,
            run_environment=RunEnvironment.PRODUCTION,
            channel_profile_id=profile.id,
            language=profile.language,
            target_duration_sec=profile.target_duration_seconds,
            overrides={
                "voice_code": profile.voice_code,
                "require_remote_render": True,
                "channel_profile_snapshot": profile.model_dump(mode="json"),
                "recent_scheduled_angles": recent_angles,
                "editorial_schedule": {
                    "version": schedule.version, "slot_date": slot_date, "scheduled_at": slot_at.isoformat(),
                    "timezone": schedule.timezone,
                },
            },
        )
        profile_key = uuid.uuid5(uuid.NAMESPACE_OID, schedule.profile_id)
        policy = schedule.publication_policy or {}
        delegate = None
        if policy.get("enabled") and datetime.fromisoformat(policy["expires_at"]) > now:
            delegate = {
                **policy, "profile_id": schedule.profile_id, "schedule_version": schedule.version,
                "slot_at": slot_at.isoformat(),
            }
        run = stage_production_run(
            session, request, f"{profile_key}:{slot_date}", key_scope="channel-schedule", publication_delegate=delegate,
        )
    schedule.last_workflow_id = uuid.UUID(run.id)
    schedule.last_slot_date = slot_date
    schedule.next_run_at = next_daily_slot(now, zone, wall_time, slot_date)
    schedule.attention_code = None
    session.commit()
    return True


async def run_channel_production_scheduler() -> None:
    from production.remote_render import remote_render_enabled
    from production.blocking import run_blocking
    from app.infrastructure.render_job_repository import get_render_job_repository

    def dispatch():
        if not remote_render_enabled():
            return
        with Session(get_engine()) as session:
            get_render_job_repository(session)
            for _ in range(10):
                if not dispatch_due_channel_schedule(session):
                    break

    while True:
        try:
            await run_blocking(dispatch)
        except Exception as exc:
            logger.warning("Channel Production scheduling failed (%s)", type(exc).__name__)
        await asyncio.sleep(15)
