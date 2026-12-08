from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
import uuid
from typing import Any, Literal

logger = logging.getLogger("visionflow.automation_batches")

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import String, cast, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.application.authorize_organization import AuthorizeOrganization
from app.application.production_intake import durable_production_enabled, stage_production_run
from app.core.oidc import VerifiedIdentity
from app.domain.authorization import Permission
from app.infrastructure.database import get_session
from app.infrastructure.membership_repository import SqlAlchemyOrganizationMembershipRepository
from app.infrastructure.models import AutomationBatch, AutomationJob, PublicationAttempt, PublisherConnection, VideoProject, WorkflowRun
from app.infrastructure.production_workflow_repository import SqlAlchemyProductionWorkflowRepository
from app.routers.auth import require_identity
from production.contracts import ProductionRunStatus, ReviewSource
from production.human_review import HumanReviewError, human_review_service
from production.input_normalizer import InputNormalizer
from production.orchestrator import orchestrator
from production.repositories.run_repository import run_repository
from production.tenant_scope import production_scope
from production.thumbnail_generator import ThumbnailGenerator


router = APIRouter(tags=["automation_batches"])

TERMINAL_STATES = {"COMPLETED", "FAILED", "CANCELLED"}
LEGACY_BATCH_RECOVERY_REQUIRED = "LEGACY_BATCH_RECOVERY_REQUIRED"
FAILED_RUN_STATES = {
    ProductionRunStatus.FAILED,
    ProductionRunStatus.CANCELLED,
    ProductionRunStatus.BLOCKED_RIGHTS,
    ProductionRunStatus.BLOCKED_FACTS,
    ProductionRunStatus.RENDER_FAILED,
    ProductionRunStatus.QC_FAILED,
}


async def _launch_job(session: Session, batch: AutomationBatch, job: AutomationJob) -> None:
    durable = durable_production_enabled()
    if durable:
        batch = session.scalar(select(AutomationBatch).where(AutomationBatch.id == batch.id)
                               .with_for_update().execution_options(populate_existing=True))
        job = session.scalar(select(AutomationJob).where(
            AutomationJob.id == job.id, AutomationJob.batch_id == batch.id,
        ).with_for_update().execution_options(populate_existing=True))
        if batch.state == "CANCELLED" or job.production_run_id:
            session.rollback()
            return
    run = _stage_batch_job(session, batch, job, durable=durable)
    session.commit()
    if not durable:
        with production_scope(str(batch.organization_id), batch.requested_by_subject):
            await orchestrator.start_run(run.id)


def _stage_batch_job(session: Session, batch: AutomationBatch, job: AutomationJob, *, durable: bool):
    settings = batch.settings if isinstance(batch.settings, dict) else {}
    normalized = InputNormalizer.normalize(
        raw_instruction=None,
        raw_sources=None,
        requested_format="short",
        language=str(settings.get("language") or "vi"),
        channel_profile_id=batch.channel_profile_id,
        target_duration_sec=job.source_payload.get("total_duration_seconds"),
        review_mode="final_only",
        overrides={
            "voice": job.source_payload.get("voice") or job.source_payload.get("voice_code"),
            "voice_code": job.source_payload.get("voice_code") or job.source_payload.get("voice"),
            "automation_batch_id": str(batch.id),
            "require_remote_render": settings.get("execution_mode") == "LOCAL_PRODUCTION",
        },
        input_mode="JSON",
        raw_script=None,
        structured_payload=job.source_payload,
        run_environment=str(settings.get("run_environment") or "PRODUCTION"),
    )
    with production_scope(str(batch.organization_id), batch.requested_by_subject):
        run = (
            stage_production_run(session, normalized, f"batch-job:{job.id}")
            if durable else orchestrator.create_run(normalized)
        )
        job.production_run_id = run.id
        job.state = "PROCESSING"
        job.attempt += 1
        job.error_code = None
        job.error_message = None
        return run


async def resume_pending_automation_jobs() -> None:
    """Recover jobs that were persisted before a web-process restart."""
    from sqlalchemy.orm import Session as SqlSession
    from app.infrastructure.database import get_engine

    with SqlSession(get_engine()) as session:
        jobs = list(session.scalars(
            select(AutomationJob).where(AutomationJob.state.in_(("QUEUED", "PROCESSING")))
        ))
        for job in jobs:
            batch = session.get(AutomationBatch, job.batch_id)
            if batch is None or batch.state == "CANCELLED":
                continue
            if job.production_run_id:
                try:
                    uuid.UUID(job.production_run_id)
                except ValueError:
                    # JSON runs lack a cross-process claim. Keep their ID for reconciliation.
                    job.error_code = LEGACY_BATCH_RECOVERY_REQUIRED
                    job.error_message = (
                        "Lượt cũ cần đối soát sau khi backend khởi động lại. "
                        "Mở Auto Production để kiểm tra bản dựng hoặc checkpoint của lượt đã lưu."
                    )
                    session.commit()
                continue
            if job.attempt >= job.max_attempts:
                continue
            try:
                await _launch_job(session, batch, job)
            except Exception as exc:
                session.rollback()
                job.state = "FAILED"
                job.error_code = type(exc).__name__[:96]
                job.error_message = str(exc)[:4000]
                session.commit()


def dispatch_ready_automation_publications_once(limit: int = 10) -> int:
    """Dispatch approved scheduled jobs without relying on an open browser tab."""
    from sqlalchemy.orm import Session as SqlSession

    from app.application.advance_workflow import AdvanceWorkflow
    from app.application.begin_manual_publish import BeginManualPublish, BeginManualPublishCommand
    from app.infrastructure.database import get_engine
    from app.infrastructure.workflow_progression_repository import SqlAlchemyWorkflowProgressionRepository
    from app.routers.workflows import _process_publication_attempt_in_background

    dispatched: list[tuple[uuid.UUID, uuid.UUID, uuid.UUID, str | None]] = []
    queued_count = 0
    now = datetime.now(timezone.utc)
    with SqlSession(get_engine()) as session:
        rows = session.execute(
            select(AutomationJob, AutomationBatch, WorkflowRun)
            .join(AutomationBatch, AutomationBatch.id == AutomationJob.batch_id)
            .join(WorkflowRun, cast(WorkflowRun.id, String) == AutomationJob.production_run_id)
            .join(VideoProject, VideoProject.id == WorkflowRun.project_id)
            .where(
                AutomationJob.auto_publish_policy == "AUTO_SCHEDULE",
                AutomationJob.state != "CANCELLED",
                AutomationBatch.state != "CANCELLED",
                WorkflowRun.state == "APPROVED",
                VideoProject.organization_id == AutomationBatch.organization_id,
                or_(
                    WorkflowRun.input_payload["production_intake"].astext.is_distinct_from("true"),
                    (AutomationJob.schedule_platform == "YOUTUBE") & (AutomationJob.scheduled_publish_at <= now),
                ),
            )
            .order_by(AutomationJob.updated_at.asc())
            .limit(max(limit * 20, 100))
        ).all()
        for job, batch, workflow in rows:
            if len(dispatched) + queued_count >= limit:
                break
            workflow_id = workflow.id
            durable = (workflow.input_payload or {}).get("production_intake") is True
            if durable:
                if not durable_production_enabled():
                    continue
                batch = session.scalar(select(AutomationBatch).where(AutomationBatch.id == batch.id)
                                       .with_for_update().execution_options(populate_existing=True))
                if batch is None or batch.state == "CANCELLED":
                    session.rollback()
                    continue
                job = session.scalar(select(AutomationJob).where(
                    AutomationJob.id == job.id, AutomationJob.batch_id == batch.id,
                ).with_for_update().execution_options(populate_existing=True))
                if (job is None or job.state == "CANCELLED"
                        or job.production_run_id != str(workflow_id)
                        or job.auto_publish_policy != "AUTO_SCHEDULE" or job.schedule_platform != "YOUTUBE"
                        or job.scheduled_publish_at is None or job.scheduled_publish_at > now):
                    session.rollback()
                    continue
                workflow = session.scalar(
                    select(WorkflowRun).join(VideoProject, VideoProject.id == WorkflowRun.project_id)
                    .where(WorkflowRun.id == workflow_id, VideoProject.organization_id == batch.organization_id)
                    .with_for_update(of=WorkflowRun).execution_options(populate_existing=True)
                )
                if workflow is None or workflow.state != "APPROVED":
                    session.rollback()
                    continue
                try:
                    AuthorizeOrganization(SqlAlchemyOrganizationMembershipRepository(session)).require(
                        batch.requested_by_subject, batch.organization_id, Permission.PUBLISH_EXECUTE,
                    )
                except PermissionError:
                    job.error_code = "PUBLISH_PERMISSION_REQUIRED"
                    job.error_message = "Automation batch owner no longer has publish permission."
                    session.commit()
                    continue

            settings = batch.settings if isinstance(batch.settings, dict) else {}
            raw_connection_id = settings.get("youtube_publisher_connection_id")
            try:
                connection_id = uuid.UUID(str(raw_connection_id))
            except (TypeError, ValueError):
                job.error_code = "YOUTUBE_CONNECTION_REQUIRED"
                job.error_message = "Automation batch has no selected YouTube publisher connection."
                if durable:
                    session.commit()
                continue
            connection = session.scalar(
                select(PublisherConnection).where(
                    PublisherConnection.id == connection_id,
                    PublisherConnection.organization_id == batch.organization_id,
                    PublisherConnection.provider == "youtube",
                    PublisherConnection.status == "active",
                )
            )
            if connection is None:
                job.error_code = "YOUTUBE_CONNECTION_UNAVAILABLE"
                job.error_message = "Selected YouTube publisher connection is unavailable."
                if durable:
                    session.commit()
                continue

            scheduled_at_iso = job.scheduled_publish_at.isoformat() if not durable and job.scheduled_publish_at else None
            organization_id = batch.organization_id
            selected_connection_id = connection.id
            try:
                result = BeginManualPublish(AdvanceWorkflow(SqlAlchemyWorkflowProgressionRepository(session))).execute(
                    BeginManualPublishCommand(
                        organization_id=batch.organization_id,
                        workflow_run_id=workflow_id,
                        publisher_connection_id=connection.id,
                        publisher_provider=connection.provider,
                        publisher_account_id=connection.provider_account_id,
                        requested_by_subject=batch.requested_by_subject,
                        note=f"[VisionFlow Automation] {job.title}",
                        scheduled_at_iso=scheduled_at_iso,
                        trace_id=uuid.uuid4().hex,
                    )
                )
            except Exception as exc:
                session.rollback()
                logger.info("Automation publication claim skipped for %s: %s", workflow_id, exc)
                continue
            if result.changed:
                if durable:
                    if job.error_code in {"PUBLISH_PERMISSION_REQUIRED", "YOUTUBE_CONNECTION_REQUIRED",
                                          "YOUTUBE_CONNECTION_UNAVAILABLE"}:
                        job.error_code = job.error_message = None
                        session.commit()
                    queued_count += 1  # The attempt outbox is the only upload dispatch in this lane.
                else:
                    dispatched.append((workflow_id, organization_id, selected_connection_id, scheduled_at_iso))

        session.commit()

    for workflow_id, organization_id, connection_id, scheduled_at_iso in dispatched:
        _process_publication_attempt_in_background(
            workflow_id,
            organization_id,
            connection_id,
            scheduled_at_iso=scheduled_at_iso,
        )
    return len(dispatched) + queued_count


async def run_automation_publication_dispatcher() -> None:
    """Continuously recover and dispatch durable automatic publications."""
    while True:
        try:
            await asyncio.to_thread(dispatch_ready_automation_publications_once)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Automation publication dispatcher failed: %s", exc)
        await asyncio.sleep(15)


class AutomationItemRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    payload: dict[str, Any]
    workflow_run_id: str | None = None
    thumbnail_urls: list[str] = Field(default_factory=list)
    selected_thumbnail_url: str | None = None

    @field_validator("payload")
    @classmethod
    def validate_visionflow_payload(cls, value: dict[str, Any]) -> dict[str, Any]:
        scenes = value.get("scenes")
        if not isinstance(scenes, list) or not 3 <= len(scenes) <= 20:
            raise ValueError("Mỗi JSON phải có từ 3 đến 20 scenes")
        if not str(value.get("title") or "").strip():
            raise ValueError("Mỗi JSON phải có title")
        for index, scene in enumerate(scenes, start=1):
            if not isinstance(scene, dict) or not str(scene.get("narration") or "").strip():
                raise ValueError(f"Scene {index} thiếu narration")
        return value


class CreateAutomationBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=160)
    channel_profile_id: str | None = Field(default=None, max_length=160)
    approval_policy: Literal["REVIEW_REQUIRED", "AUTO_APPROVE"] = "REVIEW_REQUIRED"
    language: str = Field(default="vi", min_length=2, max_length=12)
    run_environment: Literal["DEV", "PILOT", "PRODUCTION"] = "PRODUCTION"
    items: list[AutomationItemRequest] = Field(min_length=1, max_length=50)
    auto_schedule: bool = Field(default=False)
    schedule_platform: Literal["ALL", "TIKTOK", "YOUTUBE", "FACEBOOK"] = "ALL"
    schedule_start_at: str | None = Field(default=None)
    schedule_interval_minutes: int = Field(default=120, ge=15, le=1440)
    youtube_publisher_connection_id: uuid.UUID | None = None
    execution_mode: Literal["LOCAL_PRODUCTION"] | None = None

    @model_validator(mode="after")
    def validate_auto_publish_platform(self) -> "CreateAutomationBatchRequest":
        if self.auto_schedule and self.schedule_platform != "YOUTUBE":
            raise ValueError("Automated publishing currently supports YouTube only")
        if self.auto_schedule and self.youtube_publisher_connection_id is None:
            raise ValueError("YouTube publisher connection is required for automated publishing")
        if self.execution_mode == "LOCAL_PRODUCTION":
            if self.approval_policy != "REVIEW_REQUIRED" or any(item.workflow_run_id for item in self.items):
                raise ValueError("Local Production requires review and owns workflow creation")
            if self.auto_schedule:
                if not self.schedule_start_at or datetime.fromisoformat(
                    self.schedule_start_at.replace("Z", "+00:00"),
                ).utcoffset() is None:
                    raise ValueError("Local Production requires a schedule with a timezone")
        return self


class AutomationJobResponse(BaseModel):
    id: uuid.UUID
    position: int
    title: str
    state: str
    production_run_id: str | None
    progress_pct: int = 0
    current_stage: str | None = None
    error_code: str | None
    error_message: str | None
    thumbnail_urls: list[str] = Field(default_factory=list)
    selected_thumbnail_url: str | None = None
    scheduled_publish_at: str | None = None
    schedule_platform: str | None = None
    auto_publish_policy: str = "MANUAL"
    publication_state: Literal["NOT_REQUESTED", "READY", "PUBLISHING", "PUBLISHED", "FAILED"] = "NOT_REQUESTED"


class AutomationBatchResponse(BaseModel):
    id: uuid.UUID
    execution_mode: Literal["LOCAL_PRODUCTION"] | None = None
    name: str
    state: str
    approval_policy: str
    channel_profile_id: str | None
    total: int
    completed: int
    failed: int
    created_at: str
    jobs: list[AutomationJobResponse]


def _authorize(session: Session, identity: VerifiedIdentity, organization_id: uuid.UUID, permission: Permission) -> None:
    try:
        AuthorizeOrganization(SqlAlchemyOrganizationMembershipRepository(session)).require(
            identity.subject, organization_id, permission, identity.email
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Organization permission denied") from exc


def _map_run_state(run_status: ProductionRunStatus) -> str:
    if run_status == ProductionRunStatus.CANCELLED:
        return "CANCELLED"
    if run_status in FAILED_RUN_STATES:
        return "FAILED"
    if run_status == ProductionRunStatus.APPROVED:
        return "COMPLETED"
    if run_status in {ProductionRunStatus.HUMAN_REVIEW_PENDING, ProductionRunStatus.READY, ProductionRunStatus.NEEDS_REVIEW}:
        return "REVIEW_PENDING"
    if run_status in {
        ProductionRunStatus.WAITING_FOR_RENDER_WORKER,
        ProductionRunStatus.DOWNLOADING_RENDER_ASSETS,
        ProductionRunStatus.UPLOADING_RENDER,
        ProductionRunStatus.RENDERING,
        ProductionRunStatus.RENDERED,
        ProductionRunStatus.QC_RUNNING,
        ProductionRunStatus.QC_PASSED,
    }:
        return "RENDERING"
    return "PROCESSING"


def _durable_batch_snapshot(session: Session, batch: AutomationBatch, job: AutomationJob):
    try:
        workflow_id = uuid.UUID(str(job.production_run_id))
    except ValueError:
        return None
    return SqlAlchemyProductionWorkflowRepository(session).get_snapshot(batch.organization_id, workflow_id)


def _reconcile(session: Session, batch: AutomationBatch) -> list[tuple[AutomationJob, int, str | None, str]]:
    jobs = list(session.scalars(select(AutomationJob).where(AutomationJob.batch_id == batch.id).order_by(AutomationJob.position)))
    projections: list[tuple[AutomationJob, int, str | None, str]] = []
    for job in jobs:
        progress = 0
        stage = None
        publication_state = "NOT_REQUESTED"
        if job.production_run_id:
            # 1. Check if production_run_id points to a standard Studio WorkflowRun
            wf_run: WorkflowRun | None = None
            try:
                wf_id = uuid.UUID(job.production_run_id)
                wf_run = session.scalar(select(WorkflowRun).join(VideoProject, VideoProject.id == WorkflowRun.project_id)
                                        .where(WorkflowRun.id == wf_id, VideoProject.organization_id == batch.organization_id))
            except ValueError:
                wf_run = None

            if wf_run is not None and (getattr(wf_run, "input_payload", None) or {}).get("production_intake") is True:
                run = _durable_batch_snapshot(session, batch, job)
                if run is not None:
                    from production.remote_render import load_remote_run
                    with production_scope(str(batch.organization_id)):
                        run = load_remote_run(run.id, session) or run
                    job.state = _map_run_state(run.status)
                    if job.state == "FAILED":
                        job.error_code = run.status.value
                        job.error_message = run.error_message
                    progress, stage = run.progress_pct, run.current_stage
                    if wf_run.state == "PUBLISHING":
                        job.state = publication_state = "PUBLISHING"
                    elif wf_run.state == "PUBLISHED":
                        job.state, publication_state = "COMPLETED", "PUBLISHED"
                    elif wf_run.state == "APPROVED" and job.auto_publish_policy == "AUTO_SCHEDULE":
                        publication_state = "READY"
                projections.append((job, progress, stage, publication_state))
                continue

            if wf_run is not None:
                wf_state = (wf_run.state or "").upper()
                if wf_state in ("DRAFT", "READY", "QUEUED"):
                    mapped = "RENDERING"
                    stage = "Đang đợi Render Worker (CHAY_RENDER_LOCAL.bat / Cloud)"
                    progress = 30
                elif wf_state in ("RENDERING", "UPLOADING"):
                    mapped = "RENDERING"
                    stage = "Đang render video qua FFmpeg..."
                    progress = 70
                elif wf_state in ("RENDERED", "QC_PASSED", "APPROVED", "APPROVAL_PENDING"):
                    progress = 100
                    stage = "Video đã render hoàn tất"
                    if wf_state == "APPROVED":
                        mapped = "COMPLETED"
                        if job.auto_publish_policy == "AUTO_SCHEDULE":
                            publication_state = "READY"
                    elif batch.approval_policy == "AUTO_APPROVE":
                        mapped = "COMPLETED"
                        if wf_state == "APPROVAL_PENDING":
                            wf_run.state = "APPROVED"
                        if job.auto_publish_policy == "AUTO_SCHEDULE":
                            publication_state = "READY"
                    else:
                        mapped = "REVIEW_PENDING"
                elif wf_state == "PUBLISHING":
                    progress = 100
                    stage = "Đang tải video lên nền tảng"
                    mapped = "PUBLISHING"
                    publication_state = "PUBLISHING"
                elif wf_state == "PUBLISHED":
                    progress = 100
                    stage = "Đã xuất bản video"
                    mapped = "COMPLETED"
                    publication_state = "PUBLISHED"
                elif wf_state in ("FAILED", "RENDER_FAILED"):
                    mapped = "FAILED"
                    stage = f"Lỗi render: {wf_run.failure_code or 'Unknown'}"
                    job.error_code = wf_run.failure_code
                    job.error_message = wf_run.failure_detail
                    if wf_run.failure_code in {"YOUTUBE_UPLOAD_FAILED", "DATABASE_CONNECTION_LOST"}:
                        publication_state = "FAILED"
                elif wf_state == "CANCELLED":
                    mapped = "CANCELLED"
                    stage = "Đã hủy"
                else:
                    mapped = "PROCESSING"
                    stage = f"Workflow: {wf_state}"
                    progress = 40
                job.state = mapped
            else:
                # 2. Fallback to run_repository (legacy/auto_production)
                from production.remote_render import load_remote_run, remote_render_enabled

                with production_scope(str(batch.organization_id)):
                    remote = (load_remote_run(job.production_run_id, session)
                              if job.error_code == LEGACY_BATCH_RECOVERY_REQUIRED and remote_render_enabled() else None)
                    run = remote or run_repository.get(job.production_run_id)
                if run is not None:
                    progress = run.progress_pct
                    stage = run.current_stage
                    mapped = _map_run_state(run.status)
                    if job.error_code == LEGACY_BATCH_RECOVERY_REQUIRED:
                        if remote is None and mapped not in TERMINAL_STATES | {"REVIEW_PENDING"}:
                            projections.append((job, progress, stage, publication_state))
                            continue
                        job.error_code = job.error_message = None

                    # Sync generated thumbnails from run
                    if run.thumbnail_urls and not job.thumbnail_urls:
                        job.thumbnail_urls = run.thumbnail_urls
                    if run.selected_thumbnail_url and not job.selected_thumbnail_url:
                        job.selected_thumbnail_url = run.selected_thumbnail_url

                    if mapped == "REVIEW_PENDING" and batch.approval_policy == "AUTO_APPROVE":
                        try:
                            human_review_service.submit_review(
                                run_id=run.id,
                                reviewer=batch.requested_by_subject,
                                decision="APPROVED",
                                notes="Pre-authorized by durable automation batch policy.",
                                review_source=ReviewSource.REAL_OPERATOR,
                                client_source="automation_batch",
                            )
                            mapped = "COMPLETED"
                        except HumanReviewError as exc:
                            job.error_message = str(exc)
                    job.state = mapped
                    if mapped == "FAILED":
                        job.error_code = run.status.value
                        job.error_message = run.error_message
        projections.append((job, progress, stage, publication_state))

    states = {job.state for job in jobs}
    if not jobs:
        pass  # Empty batch: keep existing state
    elif batch.state == "CANCELLED":
        pass  # Batch explicitly cancelled — never override with COMPLETED/FAILED
    elif states <= TERMINAL_STATES:
        if states == {"FAILED"}:
            batch.state = "FAILED"
        elif states == {"CANCELLED"} or states <= {"CANCELLED", "FAILED"}:
            # All terminal but some/all cancelled — batch stays CANCELLED
            batch.state = "CANCELLED"
        else:
            # Mix of COMPLETED (+possibly FAILED/CANCELLED) → COMPLETED
            batch.state = "COMPLETED"
    elif "FAILED" in states:
        batch.state = "PARTIAL_FAILURE"
    elif any(state not in {"QUEUED"} for state in states):
        batch.state = "RUNNING"
    session.commit()
    return projections


def _response(batch: AutomationBatch, projections: list[tuple[AutomationJob, int, str | None, str]]) -> AutomationBatchResponse:
    jobs = [
        AutomationJobResponse(
            id=job.id,
            position=job.position,
            title=job.title,
            state=job.state,
            production_run_id=job.production_run_id,
            progress_pct=progress,
            current_stage=stage,
            error_code=job.error_code,
            error_message=job.error_message,
            thumbnail_urls=job.thumbnail_urls or [],
            selected_thumbnail_url=job.selected_thumbnail_url,
            scheduled_publish_at=job.scheduled_publish_at.isoformat() if job.scheduled_publish_at else None,
            schedule_platform=job.schedule_platform,
            auto_publish_policy=job.auto_publish_policy or "MANUAL",
            publication_state=publication_state,
        )
        for job, progress, stage, publication_state in projections
    ]
    return AutomationBatchResponse(
        id=batch.id,
        execution_mode=(getattr(batch, "settings", None) or {}).get("execution_mode"),
        name=batch.name,
        state=batch.state,
        approval_policy=batch.approval_policy,
        channel_profile_id=batch.channel_profile_id,
        total=len(jobs),
        completed=sum(item.state == "COMPLETED" for item in jobs),
        failed=sum(item.state == "FAILED" for item in jobs),
        created_at=batch.created_at.isoformat(),
        jobs=jobs,
    )


@router.post("/organizations/{organization_id}/automation-batches", response_model=AutomationBatchResponse, status_code=201)
async def create_automation_batch(
    organization_id: uuid.UUID,
    request: CreateAutomationBatchRequest,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=16, max_length=128),
    identity: VerifiedIdentity = Depends(require_identity),
    session: Session = Depends(get_session),
) -> AutomationBatchResponse:
    _authorize(session, identity, organization_id, Permission.WORKFLOW_CREATE)
    local_production = request.execution_mode == "LOCAL_PRODUCTION"
    request_fingerprint = None
    if local_production:
        canonical_request = json.dumps(
            request.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
        ).encode()
        request_fingerprint = hashlib.sha256(canonical_request).hexdigest()

    def replay(batch: AutomationBatch) -> AutomationBatchResponse:
        saved = (batch.settings or {}).get("request_fingerprint")
        if (saved is not None or local_production) and (
            saved != request_fingerprint or batch.requested_by_subject != identity.subject
        ):
            raise HTTPException(409, "Batch request changed. Submit it with a new key.")
        return _response(batch, _reconcile(session, batch))

    existing = session.scalar(select(AutomationBatch).where(
        AutomationBatch.organization_id == organization_id,
        AutomationBatch.idempotency_key == idempotency_key,
    ))
    if existing is not None:
        return replay(existing)

    if local_production:
        from app.core.config import ConfigurationError
        from app.infrastructure.render_job_repository import get_render_job_repository
        from production.remote_render import remote_render_enabled

        if not durable_production_enabled() or not remote_render_enabled():
            raise HTTPException(503, "Local Production requires the durable queue and remote Windows render configuration.")
        try:
            get_render_job_repository(session)
        except ConfigurationError as exc:
            raise HTTPException(503, "Local Production requires the PostgreSQL render queue.") from exc

    if request.auto_schedule:
        _authorize(session, identity, organization_id, Permission.PUBLISH_EXECUTE)
        connection = session.scalar(
            select(PublisherConnection).where(
                PublisherConnection.id == request.youtube_publisher_connection_id,
                PublisherConnection.organization_id == organization_id,
                PublisherConnection.provider == "youtube",
                PublisherConnection.status == "active",
            )
        )
        if connection is None:
            raise HTTPException(status_code=422, detail="Selected YouTube publisher connection is unavailable")

    batch_values = dict(
        organization_id=organization_id,
        name=request.name.strip(),
        approval_policy=request.approval_policy,
        channel_profile_id=request.channel_profile_id,
        requested_by_subject=identity.subject,
        idempotency_key=idempotency_key,
        settings={
            "language": request.language,
            "run_environment": request.run_environment,
            "execution_mode": request.execution_mode,
            "request_fingerprint": request_fingerprint,
            "youtube_publisher_connection_id": (
                str(request.youtube_publisher_connection_id) if request.youtube_publisher_connection_id else None
            ),
        },
    )
    if local_production:
        batch_id = session.scalar(insert(AutomationBatch).values(**batch_values).on_conflict_do_nothing(
            constraint="uq_automation_batches_org_idempotency",
        ).returning(AutomationBatch.id))
        if batch_id is None:
            return replay(session.scalars(select(AutomationBatch).where(
                AutomationBatch.organization_id == organization_id,
                AutomationBatch.idempotency_key == idempotency_key,
            )).one())
        batch = session.get(AutomationBatch, batch_id)
    else:
        batch = AutomationBatch(**batch_values)
        session.add(batch)
        session.flush()

    start_dt: datetime | None = None
    if request.auto_schedule and request.schedule_start_at:
        try:
            start_dt = datetime.fromisoformat(request.schedule_start_at.replace("Z", "+00:00"))
        except Exception:
            start_dt = datetime.now(timezone.utc) + timedelta(hours=2)
    elif request.auto_schedule:
        start_dt = datetime.now(timezone.utc) + timedelta(hours=2)

    jobs: list[AutomationJob] = []
    for position, item in enumerate(request.items, start=1):
        payload = item.payload
        job_sched = None
        if start_dt:
            job_sched = start_dt + timedelta(minutes=(position - 1) * request.schedule_interval_minutes)
        job = AutomationJob(
            batch_id=batch.id,
            position=position,
            title=str(payload.get("title") or f"Video {position}")[:240],
            source_payload=payload,
            production_run_id=item.workflow_run_id,
            thumbnail_urls=item.thumbnail_urls or [],
            selected_thumbnail_url=item.selected_thumbnail_url,
            scheduled_publish_at=job_sched,
            schedule_platform=request.schedule_platform if request.auto_schedule else None,
            auto_publish_policy="AUTO_SCHEDULE" if request.auto_schedule else "MANUAL",
        )
        if item.workflow_run_id:
            job.state = "QUEUED"
        session.add(job)
        jobs.append(job)
    if local_production:
        try:
            session.flush()
            for job in jobs:
                _stage_batch_job(session, batch, job, durable=True)
            session.commit()
        except ValueError as exc:
            session.rollback()
            raise HTTPException(422, "Invalid Production script or batch configuration.") from exc
        return _response(batch, _reconcile(session, batch))
    session.commit()

    for job in jobs:
        if not job.production_run_id:
            try:
                await _launch_job(session, batch, job)
            except Exception as exc:
                session.rollback()
                job.state = "FAILED"
                job.error_code = type(exc).__name__[:96]
                job.error_message = str(exc)[:4000]
                session.commit()

    return _response(batch, _reconcile(session, batch))


@router.get("/organizations/{organization_id}/automation-batches", response_model=list[AutomationBatchResponse])
def list_automation_batches(
    organization_id: uuid.UUID,
    limit: int = Query(default=20, ge=1, le=100),
    identity: VerifiedIdentity = Depends(require_identity),
    session: Session = Depends(get_session),
) -> list[AutomationBatchResponse]:
    _authorize(session, identity, organization_id, Permission.WORKFLOW_VIEW)
    batches = list(session.scalars(select(AutomationBatch).where(
        AutomationBatch.organization_id == organization_id
    ).order_by(AutomationBatch.created_at.desc()).limit(limit)))
    return [_response(batch, _reconcile(session, batch)) for batch in batches]


@router.get("/organizations/{organization_id}/automation-batches/{batch_id}", response_model=AutomationBatchResponse)
def get_automation_batch(
    organization_id: uuid.UUID,
    batch_id: uuid.UUID,
    identity: VerifiedIdentity = Depends(require_identity),
    session: Session = Depends(get_session),
) -> AutomationBatchResponse:
    _authorize(session, identity, organization_id, Permission.WORKFLOW_VIEW)
    batch = session.scalar(select(AutomationBatch).where(
        AutomationBatch.id == batch_id, AutomationBatch.organization_id == organization_id
    ))
    if batch is None:
        raise HTTPException(status_code=404, detail="Automation batch not found")
    return _response(batch, _reconcile(session, batch))


_BATCH_CANCEL_PROTECTED_WORKFLOW_STATES = frozenset({"CANCELED", "PUBLISHED", "FAILED", "PUBLISHING", "APPROVED"})
_ACTIVE_ATTEMPT_STATES = ("pending", "requested", "claimed", "uploading")


def _has_active_attempt(session: Session, workflow_run_id: uuid.UUID) -> bool:
    existing = session.scalar(
        select(PublicationAttempt.id)
        .where(
            PublicationAttempt.workflow_run_id == workflow_run_id,
            PublicationAttempt.state.in_(_ACTIVE_ATTEMPT_STATES),
        )
        .limit(1)
    )
    return isinstance(existing, uuid.UUID)


@router.post("/organizations/{organization_id}/automation-batches/{batch_id}/cancel", response_model=AutomationBatchResponse)
async def cancel_automation_batch(
    organization_id: uuid.UUID,
    batch_id: uuid.UUID,
    identity: VerifiedIdentity = Depends(require_identity),
    session: Session = Depends(get_session),
) -> AutomationBatchResponse:
    _authorize(session, identity, organization_id, Permission.WORKFLOW_ADVANCE)
    batch = session.scalar(select(AutomationBatch).where(
        AutomationBatch.id == batch_id, AutomationBatch.organization_id == organization_id
    ))
    if batch is None:
        raise HTTPException(status_code=404, detail="Automation batch not found")
    jobs = list(session.scalars(select(AutomationJob).where(AutomationJob.batch_id == batch.id)))
    if durable_production_enabled() and any(_durable_batch_snapshot(session, batch, job) for job in jobs):
        raise HTTPException(409, "Hủy batch dùng hàng đợi PostgreSQL chưa được hỗ trợ.")
    for job in jobs:
        if job.production_run_id and job.state not in TERMINAL_STATES:
            cancelled_via_orchestrator = False
            try:
                await orchestrator.cancel_run(job.production_run_id)
                cancelled_via_orchestrator = True
            except Exception as exc:  # noqa: BLE001
                # cancel_run may fail for Studio WorkflowRun IDs — log and continue
                logger.warning(
                    "cancel_run failed for job %s (run_id=%s): %s",
                    job.id, job.production_run_id, exc,
                )

            if not cancelled_via_orchestrator:
                # Fallback: production_run_id may be a Studio WorkflowRun UUID.
                # Scope strictly by organization_id and protect APPROVED/PUBLISHING/active attempts.
                try:
                    wf_id = uuid.UUID(job.production_run_id)
                    wf_run = session.scalar(
                        select(WorkflowRun)
                        .join(VideoProject, VideoProject.id == WorkflowRun.project_id)
                        .where(WorkflowRun.id == wf_id, VideoProject.organization_id == organization_id)
                        .with_for_update()
                    )
                    if (
                        wf_run is not None
                        and wf_run.state not in _BATCH_CANCEL_PROTECTED_WORKFLOW_STATES
                        and not _has_active_attempt(session, wf_run.id)
                    ):
                        old_state = wf_run.state
                        wf_run.state = "CANCELED"
                        logger.info(
                            "Directly cancelled WorkflowRun %s (was %s) for batch job %s",
                            wf_id, old_state, job.id,
                        )
                except (ValueError, Exception) as wf_err:
                    logger.warning("Could not cancel WorkflowRun for job %s: %s", job.id, wf_err)

            job.state = "CANCELLED"
    batch.state = "CANCELLED"
    session.commit()
    return _response(batch, [(job, 0, "Đã hủy", "NOT_REQUESTED") for job in jobs])


# ─────────────────────────────────────────────────────────────────────────────
# Admin: Clean up orphaned WorkflowRun records
# ─────────────────────────────────────────────────────────────────────────────
_WORKFLOW_NON_TERMINAL = ("DRAFT", "READY", "QUEUED", "PLANNING", "RENDERING",
                          "APPROVAL_PENDING", "APPROVED", "RETRY_SCHEDULED")


class OrphanCleanupResponse(BaseModel):
    cleaned_up: int
    workflow_run_ids: list[str]
    message: str


@router.post(
    "/organizations/{organization_id}/automation-batches/cleanup-orphaned-workflows",
    response_model=OrphanCleanupResponse,
    summary="Cancel WorkflowRun records left in active state by cancelled batches",
)
def cleanup_orphaned_workflow_runs(
    organization_id: uuid.UUID,
    include_all_queued: bool = Query(
        default=True,
        description="Also cancel all QUEUED WorkflowRuns for this organization",
    ),
    identity: VerifiedIdentity = Depends(require_identity),
    session: Session = Depends(get_session),
) -> OrphanCleanupResponse:
    """
    Finds all WorkflowRun records that are stuck in a non-terminal state
    (QUEUED, DRAFT, PLANNING, etc.) because their parent AutomationJob's batch
    was cancelled before the fix that directly cancels WorkflowRun was applied.

    Marks all such WorkflowRuns as CANCELED in the database.
    """
    _authorize(session, identity, organization_id, Permission.WORKFLOW_ADVANCE)

    # 1. Find all AutomationJob rows for this org whose batch is CANCELLED
    #    or whose job state is CANCELLED, with a production_run_id
    cancelled_batch_ids_q = select(AutomationBatch.id).where(
        AutomationBatch.organization_id == organization_id,
        AutomationBatch.state == "CANCELLED",
    )
    all_org_batch_ids_q = select(AutomationBatch.id).where(
        AutomationBatch.organization_id == organization_id,
    )
    orphan_jobs = list(session.scalars(
        select(AutomationJob).where(
            (AutomationJob.batch_id.in_(cancelled_batch_ids_q))
            | (
                AutomationJob.batch_id.in_(all_org_batch_ids_q)
                & (AutomationJob.state == "CANCELLED")
            ),
            AutomationJob.production_run_id.isnot(None),
        )
    ))

    cleaned_ids: list[str] = []

    for job in orphan_jobs:
        try:
            wf_id = uuid.UUID(job.production_run_id)  # type: ignore[arg-type]
        except (ValueError, TypeError):
            continue  # not a UUID — skip (might be an auto_production run ID)

        wf_run = session.scalar(
            select(WorkflowRun)
            .join(VideoProject, VideoProject.id == WorkflowRun.project_id)
            .where(VideoProject.organization_id == organization_id, WorkflowRun.id == wf_id)
            .with_for_update()
        )
        if wf_run is None:
            continue
        if wf_run.state in _BATCH_CANCEL_PROTECTED_WORKFLOW_STATES or _has_active_attempt(session, wf_run.id):
            continue  # protected or already terminal — nothing to do

        old_state = wf_run.state
        wf_run.state = "CANCELED"
        cleaned_ids.append(str(wf_id))
        logger.info(
            "cleanup_orphaned_workflow_runs: CANCELED WorkflowRun %s (was %s, job=%s, batch=%s)",
            wf_id, old_state, job.id, job.batch_id,
        )

    # 2. If include_all_queued is True, also cancel any remaining QUEUED runs for this org
    if include_all_queued:
        queued_runs = list(session.scalars(
            select(WorkflowRun)
            .join(VideoProject, VideoProject.id == WorkflowRun.project_id)
            .where(
                VideoProject.organization_id == organization_id,
                WorkflowRun.state == "QUEUED",
            )
            .with_for_update()
        ))
        for wf_run in queued_runs:
            if str(wf_run.id) not in cleaned_ids and not _has_active_attempt(session, wf_run.id):
                wf_run.state = "CANCELED"
                cleaned_ids.append(str(wf_run.id))
                logger.info(
                    "cleanup_orphaned_workflow_runs: CANCELED QUEUED WorkflowRun %s for org %s",
                    wf_run.id, organization_id,
                )

    if cleaned_ids:
        session.commit()

    return OrphanCleanupResponse(
        cleaned_up=len(cleaned_ids),
        workflow_run_ids=cleaned_ids,
        message=(
            f"Đã hủy {len(cleaned_ids)} WorkflowRun còn sót lại."
            if cleaned_ids
            else "Không tìm thấy WorkflowRun nào cần dọn dẹp."
        ),
    )


@router.post("/organizations/{organization_id}/automation-batches/{batch_id}/jobs/{job_id}/retry", response_model=AutomationBatchResponse)
async def retry_automation_job(
    organization_id: uuid.UUID,
    batch_id: uuid.UUID,
    job_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    identity: VerifiedIdentity = Depends(require_identity),
    session: Session = Depends(get_session),
) -> AutomationBatchResponse:
    _authorize(session, identity, organization_id, Permission.WORKFLOW_ADVANCE)
    batch = session.scalar(select(AutomationBatch).where(
        AutomationBatch.id == batch_id, AutomationBatch.organization_id == organization_id
    ))
    job = session.scalar(select(AutomationJob).where(
        AutomationJob.id == job_id, AutomationJob.batch_id == batch_id
    ))
    if batch is None or job is None:
        raise HTTPException(status_code=404, detail="Automation job not found")
    if durable_production_enabled() and job.production_run_id and _durable_batch_snapshot(session, batch, job):
        raise HTTPException(409, "Thử lại lượt dùng hàng đợi PostgreSQL cần đối soát checkpoint.")
    if job.production_run_id:
        run = run_repository.get(job.production_run_id)
        if run and run.status in FAILED_RUN_STATES:
            job.state = "FAILED"
    if job.state not in {"FAILED", "CANCELLED"}:
        raise HTTPException(status_code=409, detail=f"Chỉ có thể thử lại video ở trạng thái thất bại hoặc đã hủy (hiện tại: {job.state})")

    # A publish failure already has a valid rendered artifact. Retrying the
    # production pipeline creates a new run but no claimable render job, which
    # leaves the operator seeing a successful retry request followed by 204
    # worker claims. Retry the publication handoff on the original workflow and
    # preserve the YouTube connection selected for this automation batch.
    if job.error_code == "YOUTUBE_UPLOAD_FAILED" and job.production_run_id:
        settings = batch.settings if isinstance(batch.settings, dict) else {}
        raw_connection_id = settings.get("youtube_publisher_connection_id")
        try:
            workflow_run_id = uuid.UUID(str(job.production_run_id))
            publisher_connection_id = uuid.UUID(str(raw_connection_id))
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=409,
                detail="Automation batch không có kênh YouTube hợp lệ để thử đăng lại",
            ) from exc

        from app.routers.workflows import CreatePublicationAttemptRequest, create_publication_attempt

        create_publication_attempt(
            workflow_run_id=workflow_run_id,
            request=CreatePublicationAttemptRequest(
                organization_id=organization_id,
                publisher_connection_id=publisher_connection_id,
            ),
            identity=identity,
            session=session,
            background_tasks=background_tasks,
        )
        batch.state = "RUNNING"
        session.commit()
        return _response(batch, _reconcile(session, batch))

    if job.attempt >= job.max_attempts:
        job.max_attempts = job.attempt + 3  # Allow operator manual override
    batch.state = "RUNNING"
    await _launch_job(session, batch, job)
    return _response(batch, _reconcile(session, batch))


class SelectThumbnailRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    thumbnail_url: str = Field(min_length=1, max_length=2048)


@router.post("/organizations/{organization_id}/automation-batches/{batch_id}/jobs/{job_id}/thumbnail/select", response_model=AutomationBatchResponse)
async def select_job_thumbnail(
    organization_id: uuid.UUID,
    batch_id: uuid.UUID,
    job_id: uuid.UUID,
    request: SelectThumbnailRequest,
    identity: VerifiedIdentity = Depends(require_identity),
    session: Session = Depends(get_session),
) -> AutomationBatchResponse:
    _authorize(session, identity, organization_id, Permission.WORKFLOW_ADVANCE)
    batch = session.scalar(select(AutomationBatch).where(
        AutomationBatch.id == batch_id, AutomationBatch.organization_id == organization_id
    ))
    job = session.scalar(select(AutomationJob).where(
        AutomationJob.id == job_id, AutomationJob.batch_id == batch_id
    ))
    if batch is None or job is None:
        raise HTTPException(status_code=404, detail="Automation batch or job not found")

    job.selected_thumbnail_url = request.thumbnail_url
    if job.production_run_id:
        run = run_repository.get(job.production_run_id)
        if run:
            run.selected_thumbnail_url = request.thumbnail_url
            run_repository.update(run)
    session.commit()
    return _response(batch, _reconcile(session, batch))


@router.post("/organizations/{organization_id}/automation-batches/{batch_id}/jobs/{job_id}/thumbnail/regenerate", response_model=AutomationBatchResponse)
async def regenerate_job_thumbnails(
    organization_id: uuid.UUID,
    batch_id: uuid.UUID,
    job_id: uuid.UUID,
    identity: VerifiedIdentity = Depends(require_identity),
    session: Session = Depends(get_session),
) -> AutomationBatchResponse:
    _authorize(session, identity, organization_id, Permission.WORKFLOW_ADVANCE)
    batch = session.scalar(select(AutomationBatch).where(
        AutomationBatch.id == batch_id, AutomationBatch.organization_id == organization_id
    ))
    job = session.scalar(select(AutomationJob).where(
        AutomationJob.id == job_id, AutomationJob.batch_id == batch_id
    ))
    if batch is None or job is None:
        raise HTTPException(status_code=404, detail="Automation batch or job not found")

    from production.thumbnail_generator import ThumbnailGenerator
    generator = ThumbnailGenerator(organization_id=str(organization_id), strict_credential=True)

    hook_text = ""
    scenes = job.source_payload.get("scenes", [])
    if isinstance(scenes, list) and scenes:
        hook_text = str(scenes[0].get("narration") or "")

    cat = "general"
    topic_str = (job.title + " " + hook_text).lower()
    if any(k in topic_str for k in ["lịch sử", "chiến", "vua", "triều", "history", "cổ đại"]):
        cat = "history"
    elif any(k in topic_str for k in ["khoa học", "vũ trụ", "bí ẩn", "mystery", "science"]):
        cat = "mystery" if "bí ẩn" in topic_str else "science"
    elif any(k in topic_str for k in ["viral", "hot", "tin tức", "news", "trend"]):
        cat = "viral"

    run_id = job.production_run_id or f"job_{job.id.hex[:8]}"
    new_urls = await asyncio.to_thread(
        generator.generate_thumbnails,
        title=job.title,
        hook=hook_text,
        category=cat,
        run_id=run_id,
    )
    job.thumbnail_urls = new_urls
    if new_urls:
        job.selected_thumbnail_url = new_urls[0]
    if job.production_run_id:
        run = run_repository.get(job.production_run_id)
        if run:
            run.thumbnail_urls = new_urls
            if new_urls:
                run.selected_thumbnail_url = new_urls[0]
            run_repository.update(run)
    session.commit()
    return _response(batch, _reconcile(session, batch))


class ScheduleJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scheduled_publish_at: str | None = None
    schedule_platform: str | None = "ALL"
    auto_publish_policy: Literal["MANUAL", "AUTO_SCHEDULE", "AUTO_APPROVE"] = "AUTO_SCHEDULE"


@router.post("/organizations/{organization_id}/automation-batches/{batch_id}/jobs/{job_id}/schedule", response_model=AutomationBatchResponse)
async def schedule_automation_job(
    organization_id: uuid.UUID,
    batch_id: uuid.UUID,
    job_id: uuid.UUID,
    request: ScheduleJobRequest,
    identity: VerifiedIdentity = Depends(require_identity),
    session: Session = Depends(get_session),
) -> AutomationBatchResponse:
    _authorize(session, identity, organization_id, Permission.WORKFLOW_ADVANCE)
    if request.auto_publish_policy == "AUTO_SCHEDULE":
        _authorize(session, identity, organization_id, Permission.PUBLISH_EXECUTE)
    elif request.auto_publish_policy == "AUTO_APPROVE":
        _authorize(session, identity, organization_id, Permission.PUBLISH_APPROVE)
    batch = session.scalar(select(AutomationBatch).where(
        AutomationBatch.id == batch_id, AutomationBatch.organization_id == organization_id
    ).with_for_update())
    job = session.scalar(select(AutomationJob).where(
        AutomationJob.id == job_id, AutomationJob.batch_id == batch_id
    ))
    if batch is None or job is None:
        raise HTTPException(status_code=404, detail="Automation batch or job not found")
    if request.auto_publish_policy in ("AUTO_SCHEDULE", "AUTO_APPROVE") and request.schedule_platform != "YOUTUBE":
        raise HTTPException(status_code=422, detail="Automated publishing currently supports YouTube only")

    dt: datetime | None = None
    if request.scheduled_publish_at:
        try:
            dt = datetime.fromisoformat(request.scheduled_publish_at.replace("Z", "+00:00"))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid ISO datetime format: {exc}")

    job.scheduled_publish_at = dt
    job.schedule_platform = request.schedule_platform
    job.auto_publish_policy = request.auto_publish_policy

    if job.production_run_id:
        run = run_repository.get(job.production_run_id)
        if run and str(getattr(run, "organization_id", "") or "") == str(organization_id):
            run.scheduled_publish_at = dt
            run.schedule_platform = request.schedule_platform
            run.auto_publish_policy = request.auto_publish_policy
            run_repository.update(run)

    session.commit()
    return _response(batch, _reconcile(session, batch))


class BatchScheduleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start_at: str
    interval_minutes: int = Field(default=120, ge=15, le=1440)
    platform: Literal["ALL", "TIKTOK", "YOUTUBE", "FACEBOOK"] = "ALL"


@router.post("/organizations/{organization_id}/automation-batches/{batch_id}/batch-schedule", response_model=AutomationBatchResponse)
async def batch_schedule_jobs(
    organization_id: uuid.UUID,
    batch_id: uuid.UUID,
    request: BatchScheduleRequest,
    identity: VerifiedIdentity = Depends(require_identity),
    session: Session = Depends(get_session),
) -> AutomationBatchResponse:
    _authorize(session, identity, organization_id, Permission.WORKFLOW_ADVANCE)
    _authorize(session, identity, organization_id, Permission.PUBLISH_EXECUTE)
    batch = session.scalar(select(AutomationBatch).where(
        AutomationBatch.id == batch_id, AutomationBatch.organization_id == organization_id
    ).with_for_update())
    if batch is None:
        raise HTTPException(status_code=404, detail="Automation batch not found")
    if request.platform != "YOUTUBE":
        raise HTTPException(status_code=422, detail="Automated publishing currently supports YouTube only")

    try:
        base_dt = datetime.fromisoformat(request.start_at.replace("Z", "+00:00"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid ISO datetime format: {exc}")

    jobs = list(session.scalars(select(AutomationJob).where(AutomationJob.batch_id == batch.id).order_by(AutomationJob.position)))
    for idx, job in enumerate(jobs):
        sched_time = base_dt + timedelta(minutes=idx * request.interval_minutes)
        job.scheduled_publish_at = sched_time
        job.schedule_platform = request.platform
        job.auto_publish_policy = "AUTO_SCHEDULE"
        if job.production_run_id:
            run = run_repository.get(job.production_run_id)
            if run and str(getattr(run, "organization_id", "") or "") == str(organization_id):
                run.scheduled_publish_at = sched_time
                run.schedule_platform = request.platform
                run.auto_publish_policy = "AUTO_SCHEDULE"
                run_repository.update(run)

    session.commit()
    return _response(batch, _reconcile(session, batch))


class GenerateThumbnailsRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    title: str = Field(min_length=1, max_length=512)
    hook: str = Field(default="", max_length=1024)
    category: str = Field(default="viral", max_length=64)
    aspect_ratio: str = Field(default="9:16", max_length=16)
    count: int = Field(default=3, ge=1, le=5)


class GenerateThumbnailsResponse(BaseModel):
    thumbnails: list[str]


@router.post("/organizations/{organization_id}/automation-batches/generate-thumbnails", response_model=GenerateThumbnailsResponse)
async def generate_batch_thumbnails(
    organization_id: uuid.UUID,
    request: GenerateThumbnailsRequest,
    identity: VerifiedIdentity = Depends(require_identity),
    session: Session = Depends(get_session),
) -> GenerateThumbnailsResponse:
    _authorize(session, identity, organization_id, Permission.WORKFLOW_ADVANCE)

    # 1. Trích xuất API Key Gemini trực tiếp từ bảng provider_credentials trong Database
    db_gemini_key: str | None = None
    try:
        from app.core.credential_cipher import ProviderCredentialCipher
        from app.infrastructure.models import ProviderCredential

        creds = session.scalars(
            select(ProviderCredential)
            .where(
                ProviderCredential.organization_id == organization_id,
                ProviderCredential.provider.in_(("gemini", "google")),
                ProviderCredential.status == "active",
            )
            .order_by(ProviderCredential.priority.asc())
        ).all()
        for c in creds:
            try:
                decrypted = ProviderCredentialCipher.from_env().decrypt(c.secret_ciphertext)
                if decrypted and decrypted.strip():
                    db_gemini_key = decrypted.strip()
                    break
            except Exception:
                pass
    except Exception:
        pass

    if not db_gemini_key:
        from production.credential_resolver import get_gemini_api_key
        db_gemini_key = get_gemini_api_key(organization_id=str(organization_id))

    if not db_gemini_key:
        from app.core.credential_exceptions import MissingProviderCredentialError
        raise MissingProviderCredentialError(
            provider="gemini",
            feature_name="Sinh hình thu nhỏ AI (Imagen 3)",
        )

    generator = ThumbnailGenerator(api_key=db_gemini_key, organization_id=str(organization_id), strict_credential=True)

    # 2. Chạy generate_thumbnails trong thread pool với timeout tổng 25 giây.
    #    Render Free có gateway timeout 30 giây. Nếu Pollinations.ai chậm hơn 25s,
    #    trả về SVG fallback ngay đẳ response luôn về trong 30s (tránh 502 giả CORS).
    import os as _os
    _THUMBNAIL_TIMEOUT = float(_os.getenv("VISIONFLOW_THUMBNAIL_TIMEOUT_SECONDS", "25"))

    def _run_blocking() -> list[str]:
        return generator.generate_thumbnails(
            title=request.title,
            hook=request.hook,
            category=request.category,
            aspect_ratio=request.aspect_ratio,
            count=request.count,
        )

    _loop = asyncio.get_event_loop()
    try:
        urls = await asyncio.wait_for(
            _loop.run_in_executor(None, _run_blocking),
            timeout=_THUMBNAIL_TIMEOUT,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "generate_batch_thumbnails: Pollinations timed out after %.0fs — "
            "returning SVG fallbacks to keep response under Render's 30s gateway limit.",
            _THUMBNAIL_TIMEOUT,
        )
        urls = generator._create_fallback_thumbnails(
            run_id=f"timeout_{uuid.uuid4().hex[:8]}",
            title=request.title,
            count=request.count,
        )

    return GenerateThumbnailsResponse(thumbnails=urls)
