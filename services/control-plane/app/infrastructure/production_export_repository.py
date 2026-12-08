"""Project verified remote-render bytes into the canonical workflow media catalog."""

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.workflow import TERMINAL_STATES, WorkflowState
from app.infrastructure.models import MediaAsset, PublishApproval, VideoProject, WorkflowRun, WorkflowStep
from production.contracts import ProductionRun, ProductionRunStatus
from production.review_policy import require_current_operator_approval


def _lock_production_workflow(session: Session, run: ProductionRun) -> WorkflowRun | None:
    try:
        workflow_id = uuid.UUID(run.id)
    except ValueError:
        return  # Legacy Production IDs use the render snapshot alone.
    row = session.execute(
        select(WorkflowRun, VideoProject.organization_id)
        .join(VideoProject, VideoProject.id == WorkflowRun.project_id)
        .where(WorkflowRun.id == workflow_id)
        .with_for_update(of=WorkflowRun)
    ).one_or_none()
    if row is None:
        return
    workflow, organization_id = row
    if workflow.input_payload.get("production_intake") is not True:
        return
    if run.organization_id != str(organization_id):
        raise ValueError("OUTPUT_WORKFLOW_OWNER_MISMATCH")
    return workflow


def record_verified_production_export(
    session: Session, run: ProductionRun, render_job_id: uuid.UUID, *, input_rights: dict | None = None,
) -> None:
    workflow = _lock_production_workflow(session, run)
    if workflow is None:
        return
    workflow_id = workflow.id
    organization_id = uuid.UUID(run.organization_id)
    if workflow.state in TERMINAL_STATES or workflow.state in {WorkflowState.APPROVED, WorkflowState.PUBLISHING}:
        raise ValueError("OUTPUT_WORKFLOW_STATE_CONFLICT")
    artifact = run.render_artifact
    if (
        artifact is None or artifact.run_id != run.id or not artifact.storage_ref
        or not artifact.checksum_sha256 or not artifact.file_size_bytes
    ):
        raise ValueError("OUTPUT_INVALID")
    provenance = {
        "render_job_id": str(render_job_id), "review_revision": run.review_revision,
        "quality_report_id": run.quality_report.report_id if run.quality_report else None,
    }
    if input_rights is not None:
        provenance["input_rights"] = input_rights
    existing = session.scalar(select(MediaAsset).where(MediaAsset.object_key == artifact.storage_ref))
    if existing:
        if (
            existing.workflow_run_id != workflow_id or existing.organization_id != organization_id
            or existing.media_kind != "final_export" or existing.content_type != "video/mp4"
            or existing.checksum_sha256 != artifact.checksum_sha256 or existing.byte_size != artifact.file_size_bytes
            or existing.metadata_json != provenance
        ):
            raise ValueError("OUTPUT_ARTIFACT_CONFLICT")
        asset = existing
    else:
        asset = MediaAsset(
            organization_id=organization_id, workflow_run_id=workflow_id, object_key=artifact.storage_ref,
            media_kind="final_export", content_type="video/mp4", byte_size=artifact.file_size_bytes,
            checksum_sha256=artifact.checksum_sha256, metadata_json=provenance,
        )
        session.add(asset)
    if workflow.input_payload.get("publication_delegate"):
        from app.application.delegated_publication import stage_delegated_publication

        session.flush()
        stage_delegated_publication(session, workflow, run, asset)


def stage_publication_after_editorial_assessment(session: Session, run: ProductionRun, render_job_id: uuid.UUID) -> bool:
    assessment = run.quality_report.details["editorial_assessment"]
    return replace_export_quality_report(session, run, render_job_id, assessment["expected_quality_report_id"],
                                         require_workflow=True)


def replace_export_quality_report(session: Session, run: ProductionRun, render_job_id: uuid.UUID,
                                  previous_report_id: str, *, require_workflow: bool = False) -> bool:
    workflow = _lock_production_workflow(session, run)
    if workflow is None and not require_workflow:
        return False
    if workflow is None or workflow.state != WorkflowState.DRAFT or not run.render_artifact:
        raise ValueError("EDITORIAL_WORKFLOW_STATE_CONFLICT")
    artifact = run.render_artifact
    asset = session.scalar(select(MediaAsset).where(
        MediaAsset.workflow_run_id == workflow.id, MediaAsset.organization_id == uuid.UUID(run.organization_id),
        MediaAsset.media_kind == "final_export", MediaAsset.object_key == artifact.storage_ref,
        MediaAsset.checksum_sha256 == artifact.checksum_sha256,
    ))
    if not asset or asset.metadata_json.get("render_job_id") != str(render_job_id):
        raise ValueError("EDITORIAL_EXPORT_NOT_FOUND")
    if (asset.metadata_json.get("quality_report_id") != previous_report_id
            or asset.metadata_json.get("review_revision") != run.review_revision):
        raise ValueError("STALE_EDITORIAL_ASSESSMENT")
    asset.metadata_json = {
        **asset.metadata_json, "quality_report_id": run.quality_report.report_id,
        "initial_quality_report_id": asset.metadata_json.get("initial_quality_report_id", previous_report_id),
    }
    for stage in run.stages:
        if stage.stage_name == "final_qc":
            from production.orchestrator import orchestrator

            stage.output_json = run.quality_report.model_dump(mode="json")
            stage.output_hash = orchestrator.compute_input_hash(stage.output_json)
            stage.result_status = run.status
    from app.application.delegated_publication import stage_delegated_publication

    return stage_delegated_publication(session, workflow, run, asset)


def synchronize_production_review(
    session: Session, run: ProductionRun, render_job_id: uuid.UUID, *, revoking: bool = False,
) -> None:
    workflow = _lock_production_workflow(session, run)
    if workflow is None:
        return
    if workflow.state in {WorkflowState.PUBLISHING, WorkflowState.PUBLISHED}:
        raise ValueError("PUBLICATION_ALREADY_STARTED: Review cannot change an active publication")
    if workflow.state in TERMINAL_STATES:
        if revoking and workflow.state == WorkflowState.CANCELED:
            return
        raise ValueError("PRODUCTION_WORKFLOW_TERMINAL")
    prior = session.scalar(select(PublishApproval).where(PublishApproval.workflow_run_id == workflow.id))
    if revoking or run.status != ProductionRunStatus.APPROVED:
        if prior is not None:
            prior.decision = "revoked"
            receipt = session.scalar(select(WorkflowStep).where(
                WorkflowStep.workflow_run_id == workflow.id, WorkflowStep.step_key == "production_approval",
            ))
            if receipt is not None:
                receipt.state = "revoked"
        workflow.state = (
            WorkflowState.CANCELED.value if run.status == ProductionRunStatus.CANCELLED else WorkflowState.DRAFT.value
        )
        return
    require_current_operator_approval(run)
    artifact, review = run.render_artifact, run.human_review
    asset = session.scalar(select(MediaAsset).where(
        MediaAsset.workflow_run_id == workflow.id,
        MediaAsset.organization_id == uuid.UUID(run.organization_id),
        MediaAsset.object_key == artifact.storage_ref,
        MediaAsset.media_kind == "final_export",
        MediaAsset.checksum_sha256 == artifact.checksum_sha256,
    ))
    expected_provenance = {
        "render_job_id": str(render_job_id), "review_revision": run.review_revision,
        "quality_report_id": review.quality_report_id,
    }
    if asset is None or any(asset.metadata_json.get(key) != value for key, value in expected_provenance.items()):
        raise ValueError("STALE_APPROVAL: Verified export does not match the reviewed render")
    if len(review.reviewer) > 255:
        raise ValueError("Reviewer identity exceeds the approval catalog limit")
    if prior is None:
        prior = PublishApproval(workflow_run_id=workflow.id)
        session.add(prior)
    prior.export_asset_id = asset.id
    prior.decision = "approved"
    prior.reviewer_subject = review.reviewer
    prior.note = review.notes
    workflow.state = WorkflowState.APPROVED.value
    step = session.scalar(select(WorkflowStep).where(
        WorkflowStep.workflow_run_id == workflow.id, WorkflowStep.step_key == "production_approval",
    ))
    if step is None:
        step = WorkflowStep(workflow_run_id=workflow.id, step_key="production_approval")
        session.add(step)
    step.state = "approved"
    step.output_payload = {
        "review_id": review.review_id, "review_revision": run.review_revision,
        "artifact_id": str(asset.id), "artifact_sha256": artifact.checksum_sha256,
        "approval_subject_sha256": review.subject_sha256, "reviewer_subject": review.reviewer,
    }
