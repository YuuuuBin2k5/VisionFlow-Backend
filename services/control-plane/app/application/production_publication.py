"""Accept a reviewed Production video for the existing YouTube publisher."""

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.application.advance_workflow import AdvanceWorkflow, WorkflowStateConflict
from app.application.begin_manual_publish import BeginManualPublish, BeginManualPublishCommand
from app.domain.workflow import WorkflowState
from app.infrastructure.database import get_engine
from app.infrastructure.models import (
    PublicationAttempt,
    PublisherConnection,
    RenderJob,
    VideoProject,
    WorkflowRun,
    WorkflowStep,
)
from app.infrastructure.workflow_progression_repository import SqlAlchemyWorkflowProgressionRepository
from production.contracts import ProductionRun, ProductionRunStatus
from production.tenant_scope import current_scope


def request_production_publication(
    run_id: str,
    connection_id: uuid.UUID,
    *,
    expected_revision: int | None = None,
    expected_artifact_sha256: str | None = None,
) -> dict | None:
    """Return None for a legacy run. Durable intake always uses PostgreSQL."""
    try:
        workflow_id = uuid.UUID(run_id)
    except ValueError:
        return None
    scope = current_scope()
    if not scope or not scope.subject:
        raise PermissionError("Publication requires an authorized organization and actor")
    organization_id = uuid.UUID(scope.organization_id)
    with Session(get_engine()) as session:
        workflow = session.scalar(select(WorkflowRun).join(VideoProject).where(
            WorkflowRun.id == workflow_id, VideoProject.organization_id == organization_id,
        ).with_for_update(of=WorkflowRun))
        if workflow is None or workflow.input_payload.get("production_intake") is not True:
            return None
        connection = session.scalar(select(PublisherConnection).where(
            PublisherConnection.id == connection_id, PublisherConnection.organization_id == organization_id,
            PublisherConnection.provider == "youtube", PublisherConnection.status == "active",
        ))
        if connection is None:
            raise LookupError("Active YouTube connection not found")
        repository = SqlAlchemyWorkflowProgressionRepository(session)
        approved = repository._approved_artifact_payload(workflow)
        approved_sha = str(approved.get("checksum_sha256") or "").lower()
        approved_revision = approved.get("review_revision")

        # Cross-check the latest locked RenderJob snapshot so edits or re-renders
        # after approval can never slip through under a stale PublishApproval.
        latest_job = session.scalar(
            select(RenderJob)
            .where(RenderJob.run_id == run_id)
            .order_by(RenderJob.created_at.desc(), RenderJob.id.desc())
            .limit(1)
            .with_for_update()
        )
        if latest_job is not None and isinstance((latest_job.render_spec_json or {}).get("run_snapshot"), dict):
            snapshot = ProductionRun.model_validate(latest_job.render_spec_json["run_snapshot"])
            snap_sha = (snapshot.render_artifact.checksum_sha256 or "").lower() if snapshot.render_artifact else ""
            if (
                (approved_revision is not None and snapshot.review_revision != approved_revision)
                or not snap_sha
                or snap_sha != approved_sha
            ):
                raise WorkflowStateConflict(
                    "STALE_APPROVAL: Video or revision changed after approval; re-approve before publishing"
                )
            if (
                workflow.state not in {WorkflowState.PUBLISHING.value, WorkflowState.PUBLISHED.value}
                and snapshot.status != ProductionRunStatus.APPROVED
                and workflow.input_payload.get("publication_delegate") is None
            ):
                raise WorkflowStateConflict(
                    "STALE_APPROVAL: Approval was revoked or superseded; re-approve before publishing"
                )

        if expected_revision is not None and approved_revision is not None and expected_revision != approved_revision:
            raise WorkflowStateConflict(
                "STALE_PUBLISH: Revision changed after review; refresh and re-approve before publishing"
            )
        if expected_artifact_sha256 is not None and expected_artifact_sha256.strip().lower() != approved_sha:
            raise WorkflowStateConflict(
                "STALE_PUBLISH: Video checksum changed after review; refresh and re-approve before publishing"
            )

        metadata = session.scalar(select(WorkflowStep).where(
            WorkflowStep.workflow_run_id == workflow_id, WorkflowStep.step_key == "publish",
        ))
        if workflow.state in {WorkflowState.PUBLISHING.value, WorkflowState.PUBLISHED.value}:
            if not metadata or (metadata.output_payload or {}).get("publisher_connection_id") != str(connection_id):
                raise WorkflowStateConflict("A publication already targets another connection")
        else:
            BeginManualPublish(AdvanceWorkflow(repository)).execute(BeginManualPublishCommand(
                organization_id=organization_id, workflow_run_id=workflow_id,
                publisher_connection_id=connection_id, publisher_provider=connection.provider,
                publisher_account_id=connection.provider_account_id, requested_by_subject=scope.subject,
            ))
        attempt = session.scalar(select(PublicationAttempt).where(
            PublicationAttempt.workflow_run_id == workflow_id,
            PublicationAttempt.publisher_connection_id == connection_id,
        ).order_by(PublicationAttempt.attempt_number.desc()).limit(1))
        if attempt is None:
            raise WorkflowStateConflict("Publication attempt requires reconciliation")
        is_published = workflow.state == WorkflowState.PUBLISHED.value
        return {
            "run_id": run_id,
            "publication_id": str(attempt.id),
            "status": "PUBLISHED" if is_published else "PUBLISHING",
            "provider_confirmed": is_published,
            "platform": "youtube",
            "channel_id": connection.provider_account_id,
            "approved_revision": approved_revision,
            "approved_artifact_sha256": approved_sha,
        }
