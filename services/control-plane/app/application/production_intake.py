"""Control Plane entry point for durable Production commands and queries."""

import hashlib
import os
import uuid
from datetime import datetime, timezone

from sqlalchemy.orm import Session
from sqlalchemy import select

from app.application.create_short_form import CreateShortFormCommand
from app.application.youtube_publication_verification import YOUTUBE_PROCESSING, YOUTUBE_PROCESSING_FAILED
from app.infrastructure.database import get_engine
from app.infrastructure.models import PublicationAttempt, PublisherConnection, WorkflowStep
from app.infrastructure.production_workflow_repository import DISPATCH_STEP
from app.infrastructure.production_workflow_repository import SqlAlchemyProductionWorkflowRepository
from production.contracts import AutoVideoRequest, ProductionRun
from production.orchestrator import orchestrator
from production.tenant_scope import current_scope


def durable_production_enabled() -> bool:
    return os.getenv("VISIONFLOW_DURABLE_PRODUCTION", "") == "1"


def stage_production_run(
    session: Session, request: AutoVideoRequest, key: str | None, *, key_scope: str | None = None,
    publication_delegate: dict | None = None,
) -> ProductionRun:
    scope = current_scope()
    if not scope or not scope.subject:
        raise PermissionError("Production requires an authorized organization and actor")
    if key is not None and not 16 <= len(key.strip()) <= 128:
        raise ValueError("Idempotency-Key must be 16 to 128 characters")
    organization_id = uuid.UUID(scope.organization_id)
    key_material = f"{organization_id}:{key.strip() if key else uuid.uuid4().hex}"
    if key_scope is not None:
        key_material = f"{key_scope}:{key_material}"
    command_key = "production:" + hashlib.sha256(key_material.encode()).hexdigest()
    request = request.model_copy(update={"request_id": command_key})
    snapshot = orchestrator.build_run(request, "pending")
    brief = (request.instruction or request.raw_script or "Auto Production").strip()
    title = str((request.structured_payload or {}).get("title") or brief)[:240].strip()
    input_payload = {"production_intake": True}
    if key_scope == "channel-schedule":
        input_payload["channel_schedule_profile"] = request.channel_profile_id
    if publication_delegate is not None:
        input_payload["publication_delegate"] = publication_delegate
    command = CreateShortFormCommand(
        organization_id=organization_id,
        title=title or "Auto Production",
        brief=brief or "Auto Production",
        idempotency_key=command_key,
        input_payload=input_payload,
    )
    repo = SqlAlchemyProductionWorkflowRepository(session)
    workflow_id = repo.accept(command, snapshot)
    return repo.get_snapshot(organization_id, workflow_id)


def accept_production_run(request: AutoVideoRequest, key: str | None) -> ProductionRun:
    with Session(get_engine()) as session:
        snapshot = stage_production_run(session, request, key)
        session.commit()
        return snapshot


def get_production_snapshot(run_id: str) -> ProductionRun | None:
    scope = current_scope()
    if not scope:
        return None
    try:
        workflow_id = uuid.UUID(run_id)
    except ValueError:
        return None
    with Session(get_engine()) as session:
        run = SqlAlchemyProductionWorkflowRepository(session).get_snapshot(uuid.UUID(scope.organization_id), workflow_id)
        if run and run.status.value == "CREATED" and run.request.overrides.get("require_remote_render") is True:
            from app.application.production_dispatch import remote_dispatch_configured

            if not remote_dispatch_configured(session):
                return run.model_copy(update={"dispatch_wait_reason": "REMOTE_RENDER_CONFIGURATION_REQUIRED"})
        return run


def list_production_snapshots(limit: int) -> list[ProductionRun]:
    scope = current_scope()
    if not scope:
        return []
    with Session(get_engine()) as session:
        return SqlAlchemyProductionWorkflowRepository(session).list_snapshots(uuid.UUID(scope.organization_id), limit)


def project_youtube_publication(run: ProductionRun) -> ProductionRun:
    scope = current_scope()
    if not scope or run.organization_id != scope.organization_id:
        return run
    try:
        workflow_id = uuid.UUID(run.id)
    except ValueError:
        return run
    with Session(get_engine()) as session:
        if not session.scalar(select(WorkflowStep.id).where(
            WorkflowStep.workflow_run_id == workflow_id, WorkflowStep.step_key == DISPATCH_STEP,
        )):
            return run
        row = session.execute(select(PublicationAttempt, PublisherConnection).join(PublisherConnection).where(
            PublicationAttempt.workflow_run_id == workflow_id,
            PublisherConnection.organization_id == uuid.UUID(scope.organization_id),
            PublisherConnection.provider == "youtube",
        ).order_by(PublicationAttempt.attempt_number.desc()).limit(1)).first()
        projected = {"status": "AVAILABLE"}
        if row:
            attempt, connection = row
            status = "PUBLISHING"
            if attempt.failure_code == "PUBLICATION_DELEGATION_REVOKED":
                status = "AVAILABLE"
            elif attempt.state == "succeeded":
                status = "PUBLISHED"
            elif attempt.state == "failed":
                status = "FAILED"
            elif attempt.failure_code in {"UPLOAD_RECONCILIATION_REQUIRED", "UPLOAD_SESSION_EXPIRED",
                                          YOUTUBE_PROCESSING, YOUTUBE_PROCESSING_FAILED}:
                status = "RECONCILIATION_REQUIRED"
            projected = {"status": status, "channel_name": connection.display_name}
            if attempt.failure_code == "UPLOAD_SESSION_EXPIRED":
                projected["reason"] = "UPLOAD_SESSION_EXPIRED"
                projected["attempt_id"] = str(attempt.id)
            elif attempt.failure_code in {YOUTUBE_PROCESSING, YOUTUBE_PROCESSING_FAILED}:
                projected["reason"] = attempt.failure_code
                if attempt.failure_code == YOUTUBE_PROCESSING_FAILED:
                    projected["attempt_id"] = str(attempt.id)
            elif status == "PUBLISHING":
                if attempt.state == "requested":
                    projected["reason"] = "WAITING_FOR_PUBLISHER"
                elif attempt.state in {"claimed", "uploading"} and attempt.lease_expires_at:
                    if attempt.lease_expires_at <= datetime.now(timezone.utc):
                        projected["reason"] = "WAITING_FOR_PUBLISHER_RECOVERY"
                    else:
                        projected["reason"] = "PUBLISHER_PREPARING" if attempt.state == "claimed" else "UPLOAD_IN_PROGRESS"
            if status == "PUBLISHED":
                projected["video_url"] = attempt.external_url
        return run.model_copy(update={"youtube_publication": projected})
