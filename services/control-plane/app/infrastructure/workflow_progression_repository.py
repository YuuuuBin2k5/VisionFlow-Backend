from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.application.advance_workflow import (
    AdvanceWorkflowCommand,
    WorkflowStateConflict,
    WorkflowTransitionResult,
)
from app.domain.workflow import WorkflowState, require_transition
from app.infrastructure.models import (
    MediaAsset,
    OutboxEvent,
    PublicationAttempt,
    PublishApproval,
    VideoProject,
    WorkflowRun,
    WorkflowStep,
)


class SqlAlchemyWorkflowProgressionRepository:
    """Serialized PostgreSQL transitions with idempotent worker-result submission."""

    def __init__(self, session: Session, *, commit_on_advance: bool = True) -> None:
        self._session = session
        self._commit_on_advance = commit_on_advance

    def advance(self, command: AdvanceWorkflowCommand) -> WorkflowTransitionResult:
        try:
            return self._advance(command)
        except Exception:
            self._session.rollback()
            raise

    def _advance(self, command: AdvanceWorkflowCommand) -> WorkflowTransitionResult:
        workflow_run = self._session.scalar(
            select(WorkflowRun)
            .join(VideoProject, VideoProject.id == WorkflowRun.project_id)
            .where(VideoProject.organization_id == command.organization_id)
            .where(WorkflowRun.id == command.workflow_run_id)
            .with_for_update()
        )
        if workflow_run is None:
            raise LookupError(f"workflow run '{command.workflow_run_id}' was not found")
        if (getattr(workflow_run, "input_payload", None) or {}).get("production_intake") is True:
            if command.target_state in {WorkflowState.APPROVAL_PENDING, WorkflowState.APPROVED}:
                raise WorkflowStateConflict("Production approval requires the reviewed render revision")
            if command.target_state == WorkflowState.PUBLISHED:
                evidence = command.output_payload
                if (not evidence.get("verified_channel_id")
                        or evidence.get("verified_processing_status") != "succeeded"
                        or evidence.get("verified_privacy_status") != "unlisted"):
                    raise WorkflowStateConflict("Production publication requires provider verification")

        current_state = WorkflowState(workflow_run.state)
        if current_state == command.target_state:
            if command.target_state == WorkflowState.APPROVED:
                expected_sha = command.output_payload.get("expected_artifact_sha256")
                expected_rev = command.output_payload.get("expected_revision")
                if expected_sha is not None or expected_rev is not None:
                    approval_row = self._session.scalar(
                        select(PublishApproval).where(
                            PublishApproval.workflow_run_id == workflow_run.id,
                            PublishApproval.decision == "approved",
                        )
                    )
                    if approval_row is None:
                        self._session.rollback()
                        raise WorkflowStateConflict(
                            "STALE_APPROVAL: Active approval receipt is missing or revoked; refresh preview before approving"
                        )
                    approved_asset = (
                        self._session.get(MediaAsset, approval_row.export_asset_id)
                        if approval_row is not None
                        else None
                    )
                    actual_sha = (
                        (approved_asset.checksum_sha256 or "").lower()
                        if approved_asset is not None
                        else ""
                    )
                    actual_rev = (
                        (approved_asset.metadata_json or {}).get("review_revision")
                        if approved_asset is not None and isinstance(approved_asset.metadata_json, dict)
                        else None
                    )
                    if expected_sha is not None and (
                        not actual_sha or str(expected_sha).strip().lower() != actual_sha
                    ):
                        self._session.rollback()
                        raise WorkflowStateConflict(
                            "STALE_APPROVAL: Rendered MP4 checksum changed; refresh preview before approving"
                        )
                    if expected_rev is not None and actual_rev is not None and expected_rev != actual_rev:
                        self._session.rollback()
                        raise WorkflowStateConflict(
                            "STALE_APPROVAL: Revision changed; refresh preview before approving"
                        )
            self._session.rollback()
            return WorkflowTransitionResult(
                workflow_run_id=uuid.UUID(str(workflow_run.id)),
                state=current_state,
                changed=False,
            )
        if current_state != command.expected_state:
            raise WorkflowStateConflict(
                f"workflow run '{workflow_run.id}' is '{current_state}', expected '{command.expected_state}'"
            )
        require_transition(current_state, command.target_state)

        step_key = _step_key_for(command.target_state)
        workflow_step = self._session.scalar(
            select(WorkflowStep)
            .where(
                WorkflowStep.workflow_run_id == workflow_run.id,
                WorkflowStep.step_key == step_key,
            )
            .with_for_update()
        )
        if workflow_step is None:
            workflow_step = WorkflowStep(
                workflow_run_id=workflow_run.id,
                step_key=step_key,
                state=command.target_state.value,
                attempt_count=1,
                output_payload=command.output_payload,
            )
            self._session.add(workflow_step)
        else:
            workflow_step.state = command.target_state.value
            workflow_step.attempt_count += 1
            workflow_step.output_payload = command.output_payload

        workflow_run.state = command.target_state.value
        if command.target_state == WorkflowState.QA_PENDING:
            self._record_rendered_artifact(workflow_run, command)
        if command.target_state == WorkflowState.APPROVED:
            self._record_publish_approval(workflow_run, command)
        event_payload: dict[str, object] = {
            "workflow_run_id": str(workflow_run.id),
            "organization_id": str(command.organization_id),
            "from_state": current_state.value,
            "to_state": command.target_state.value,
            "step_key": step_key,
        }
        if command.target_state == WorkflowState.QUEUED:
            project = self._session.get(VideoProject, workflow_run.project_id)
            if project is None:
                raise LookupError(f"project for workflow run '{workflow_run.id}' was not found")
            event_payload["intake"] = {
                "title": project.title,
                "brief": project.brief,
                "format_profile": project.format_profile,
                "timezone": project.timezone,
                "input_payload": workflow_run.input_payload,
                "prompt_manifest": workflow_run.prompt_manifest,
            }
            render_plan = command.output_payload.get("render_plan")
            if isinstance(render_plan, dict):
                event_payload["render_plan"] = render_plan
        if command.target_state == WorkflowState.PUBLISHING:
            event_payload["publisher_connection_id"] = command.output_payload.get("publisher_connection_id")
            event_payload["publish_artifact"] = self._approved_artifact_payload(workflow_run)
            self._create_initial_publication_attempt(workflow_run, command)
        self._session.add(
            OutboxEvent(
                aggregate_type="workflow_run",
                aggregate_id=workflow_run.id,
                event_type="visionflow.workflow_run.state_changed.v1",
                payload=event_payload,
                trace_id=command.trace_id,
            )
        )
        if self._commit_on_advance:
            self._session.commit()
        else:
            self._session.flush()
        return WorkflowTransitionResult(
            workflow_run_id=uuid.UUID(str(workflow_run.id)),
            state=command.target_state,
            changed=True,
        )

    def _record_rendered_artifact(self, workflow_run: WorkflowRun, command: AdvanceWorkflowCommand) -> None:
        payload = command.output_payload
        object_key = payload.get("object_key")
        content_type = payload.get("content_type")
        byte_size = payload.get("byte_size")
        checksum = payload.get("checksum_sha256")
        fingerprint = payload.get("render_plan_hash")
        if not isinstance(object_key, str) or not object_key.strip():
            raise ValueError("QA_PENDING requires an artifact object_key")
        if not isinstance(content_type, str) or not content_type.startswith("video/"):
            raise ValueError("QA_PENDING requires a video artifact content_type")
        if not isinstance(byte_size, int) or isinstance(byte_size, bool) or byte_size < 1:
            raise ValueError("QA_PENDING requires a positive artifact byte_size")
        if not isinstance(checksum, str) or len(checksum) != 64:
            raise ValueError("QA_PENDING requires a SHA-256 artifact checksum")
        if not isinstance(fingerprint, str) or len(fingerprint) != 64:
            raise ValueError("QA_PENDING requires a render plan fingerprint")

        existing = self._session.scalar(
            select(MediaAsset).where(
                MediaAsset.workflow_run_id == workflow_run.id,
                MediaAsset.media_kind == "final_export"
            )
        )
        if existing:
            checksum_changed = (existing.checksum_sha256 or "").lower() != checksum.lower()
            existing.object_key = object_key
            existing.content_type = content_type
            existing.byte_size = byte_size
            existing.checksum_sha256 = checksum
            existing.metadata_json = {"render_plan_hash": fingerprint}
            if checksum_changed:
                prior_approval = self._session.scalar(
                    select(PublishApproval).where(PublishApproval.workflow_run_id == workflow_run.id)
                )
                if prior_approval is not None and prior_approval.decision == "approved":
                    prior_approval.decision = "revoked"
        else:
            self._session.add(
                MediaAsset(
                    organization_id=command.organization_id,
                    workflow_run_id=workflow_run.id,
                    object_key=object_key,
                    media_kind="final_export",
                    content_type=content_type,
                    byte_size=byte_size,
                    checksum_sha256=checksum,
                    metadata_json={"render_plan_hash": fingerprint},
                )
            )

    def _record_publish_approval(self, workflow_run: WorkflowRun, command: AdvanceWorkflowCommand) -> None:
        """Persist the exact final export accepted by the human approval boundary."""
        asset = self._latest_final_export(workflow_run, command.organization_id)
        if asset is None:
            raise ValueError("APPROVED requires a persisted final export")
        expected_sha = command.output_payload.get("expected_artifact_sha256")
        if isinstance(expected_sha, str) and expected_sha.strip():
            actual_sha = (asset.checksum_sha256 or "").lower()
            if not actual_sha or expected_sha.strip().lower() != actual_sha:
                raise WorkflowStateConflict(
                    "STALE_APPROVAL: Rendered MP4 checksum changed; refresh preview before approving"
                )
        expected_revision = command.output_payload.get("expected_revision")
        asset_revision = (asset.metadata_json or {}).get("review_revision") if isinstance(asset.metadata_json, dict) else None
        if expected_revision is not None and asset_revision is not None and expected_revision != asset_revision:
            raise WorkflowStateConflict(
                "STALE_APPROVAL: Revision changed; refresh preview before approving"
            )
        reviewer_subject = command.output_payload.get("reviewer_subject")
        if not isinstance(reviewer_subject, str) or not reviewer_subject.strip():
            raise ValueError("APPROVED requires a reviewer_subject")
        note = command.output_payload.get("note")
        if note is not None and not isinstance(note, str):
            raise ValueError("APPROVED note must be a string")
        # Persist the exact approved asset & checksum on the approval step so later
        # publish checks detect in-place artifact changes.
        approval_step = self._session.scalar(
            select(WorkflowStep).where(
                WorkflowStep.workflow_run_id == workflow_run.id,
                WorkflowStep.step_key == "approval",
            )
        )
        if approval_step is not None:
            approval_step.output_payload = {
                **(approval_step.output_payload if isinstance(approval_step.output_payload, dict) else {}),
                "approved_asset_id": str(asset.id),
                "approved_artifact_sha256": asset.checksum_sha256,
                "approved_revision": asset_revision,
            }
        existing_approval = self._session.scalar(
            select(PublishApproval).where(PublishApproval.workflow_run_id == workflow_run.id)
        )
        if existing_approval:
            existing_approval.export_asset_id = asset.id
            existing_approval.decision = "approved"
            existing_approval.reviewer_subject = reviewer_subject.strip()
            existing_approval.note = note
        else:
            self._session.add(
                PublishApproval(
                    workflow_run_id=workflow_run.id,
                    export_asset_id=asset.id,
                    decision="approved",
                    reviewer_subject=reviewer_subject.strip(),
                    note=note,
                )
            )

    def _approved_artifact_payload(self, workflow_run: WorkflowRun) -> dict[str, object]:
        """Resolve publish input from the immutable approval record, never step JSON."""
        approval = self._session.scalar(
            select(PublishApproval)
            .where(PublishApproval.workflow_run_id == workflow_run.id, PublishApproval.decision == "approved")
            .with_for_update()
        )
        asset = None
        if approval is not None:
            asset = self._session.get(MediaAsset, approval.export_asset_id)
        if (getattr(workflow_run, "input_payload", None) or {}).get("production_intake") is True:
            step = self._session.scalar(select(WorkflowStep).where(
                WorkflowStep.workflow_run_id == workflow_run.id, WorkflowStep.step_key == "production_approval",
            ))
            receipt = (step.output_payload or {}) if step is not None and step.state == "approved" else {}
            if approval is None:
                delegated = self._session.scalar(select(WorkflowStep).where(
                    WorkflowStep.workflow_run_id == workflow_run.id, WorkflowStep.step_key == "delegated_publication",
                    WorkflowStep.state == "authorized",
                ))
                if delegated is not None:
                    receipt = delegated.output_payload
                    asset = self._session.get(MediaAsset, uuid.UUID(receipt["artifact_id"]))
            latest_export = self._session.scalar(
                select(MediaAsset)
                .where(
                    MediaAsset.workflow_run_id == workflow_run.id,
                    MediaAsset.media_kind == "final_export",
                )
                .order_by(MediaAsset.created_at.desc(), MediaAsset.id.desc())
                .limit(1)
            )
            if (asset is None or asset.workflow_run_id != workflow_run.id
                    or receipt.get("artifact_id") != str(asset.id)
                    or (receipt.get("organization_id") and receipt["organization_id"] != str(asset.organization_id))
                    or receipt.get("artifact_sha256") != asset.checksum_sha256
                    or receipt.get("review_revision") != (asset.metadata_json or {}).get("review_revision")
                    or (latest_export is not None and (
                        latest_export.id != asset.id
                        or latest_export.checksum_sha256 != asset.checksum_sha256
                        or (latest_export.metadata_json or {}).get("review_revision") != receipt.get("review_revision")
                    ))):
                raise WorkflowStateConflict("Production publication requires a verified approval receipt")
        else:
            asset = verify_approved_export_for_publish(
                self._session,
                workflow_run,
                lock_approval=True,
                preloaded_approval=approval,
                preloaded_asset=asset,
            )

        if asset is None or asset.workflow_run_id != workflow_run.id:
            raise WorkflowStateConflict("PUBLISHING requires an approved final export")
        return {
            "asset_id": str(asset.id),
            "object_key": asset.object_key,
            "content_type": asset.content_type,
            "byte_size": asset.byte_size,
            "checksum_sha256": asset.checksum_sha256,
            "review_revision": (asset.metadata_json or {}).get("review_revision") if isinstance(asset.metadata_json, dict) else None,
        }

    def _latest_final_export(self, workflow_run: WorkflowRun, organization_id: uuid.UUID) -> MediaAsset | None:
        """STRICT: Retrieve only the real, verified media asset produced for THIS exact workflow run."""
        return self._session.scalar(
            select(MediaAsset)
            .where(
                MediaAsset.organization_id == organization_id,
                MediaAsset.workflow_run_id == workflow_run.id,
                MediaAsset.media_kind.in_(["final_export", "video", "rendered_video", "export"]),
            )
            .order_by(MediaAsset.created_at.desc())
            .with_for_update()
        )

    def _create_initial_publication_attempt(self, workflow_run: WorkflowRun, command: AdvanceWorkflowCommand) -> None:
        """Create or reuse the publish lease and its outbox event in the state-change transaction."""
        connection_id = command.output_payload.get("publisher_connection_id")
        requested_by = command.output_payload.get("requested_by_subject")
        if not isinstance(connection_id, str) or not isinstance(requested_by, str) or not requested_by.strip():
            raise ValueError("PUBLISHING requires publisher connection and requester")

        # Check if an active attempt already exists for this workflow run
        existing_attempt = self._session.scalar(
            select(PublicationAttempt)
            .where(
                PublicationAttempt.workflow_run_id == workflow_run.id,
                PublicationAttempt.state.in_(["requested", "created", "uploading", "pending"]),
            )
            .order_by(PublicationAttempt.attempt_number.desc())
        )
        if existing_attempt:
            existing_attempt.publisher_connection_id = uuid.UUID(connection_id)
            existing_attempt.requested_by_subject = requested_by.strip()
            self._session.flush()
            return

        max_attempt = self._session.scalar(
            select(func.max(PublicationAttempt.attempt_number))
            .where(PublicationAttempt.workflow_run_id == workflow_run.id)
        )
        next_attempt_number = (max_attempt or 0) + 1

        attempt = PublicationAttempt(
            workflow_run_id=workflow_run.id,
            publisher_connection_id=uuid.UUID(connection_id),
            attempt_number=next_attempt_number,
            state="requested",
            requested_by_subject=requested_by.strip(),
        )
        self._session.add(attempt)
        self._session.flush()
        self._session.add(
            OutboxEvent(
                aggregate_type="publication_attempt",
                aggregate_id=attempt.id,
                event_type="visionflow.publication_attempt.requested.v1",
                payload={
                    "publication_attempt_id": str(attempt.id),
                    "workflow_run_id": str(workflow_run.id),
                    "organization_id": str(command.organization_id),
                    "publisher_connection_id": connection_id,
                },
                trace_id=command.trace_id,
            )
        )


def verify_approved_export_for_publish(
    session: Session,
    workflow_run: WorkflowRun,
    organization_id: uuid.UUID | None = None,
    *,
    expected_revision: int | None = None,
    expected_artifact_sha256: str | None = None,
    lock_approval: bool = True,
    preloaded_approval: PublishApproval | None = None,
    preloaded_asset: MediaAsset | None = None,
) -> MediaAsset:
    """Verify an active, unsuperseded PublishApproval and optional revision/SHA-256 binding."""
    approval = preloaded_approval
    if approval is None:
        approval_query = select(PublishApproval).where(
            PublishApproval.workflow_run_id == workflow_run.id,
            PublishApproval.decision == "approved",
        )
        if lock_approval:
            approval_query = approval_query.with_for_update()
        approval = session.scalar(approval_query)

    if approval is None:
        revoked = session.scalar(
            select(PublishApproval).where(
                PublishApproval.workflow_run_id == workflow_run.id,
                PublishApproval.decision == "revoked",
            )
        )
        if revoked is not None:
            raise WorkflowStateConflict(
                "STALE_APPROVAL: Rendered MP4 changed after approval; re-approve before publishing"
            )
        raise WorkflowStateConflict("PUBLISHING requires an approved final export")

    asset = preloaded_asset if preloaded_asset is not None else session.get(MediaAsset, approval.export_asset_id)
    if (
        asset is None
        or asset.workflow_run_id != workflow_run.id
        or (organization_id is not None and asset.organization_id != organization_id)
    ):
        raise WorkflowStateConflict("PUBLISHING requires an approved final export")

    approval_step = session.scalar(
        select(WorkflowStep).where(
            WorkflowStep.workflow_run_id == workflow_run.id,
            WorkflowStep.step_key == "approval",
        )
    )
    recorded_sha = (
        (approval_step.output_payload or {}).get("approved_artifact_sha256")
        if approval_step is not None and isinstance(approval_step.output_payload, dict)
        else None
    )
    actual_sha = (asset.checksum_sha256 or "").lower()
    if recorded_sha and actual_sha != str(recorded_sha).lower():
        raise WorkflowStateConflict(
            "STALE_APPROVAL: Rendered MP4 checksum changed after approval; re-approve before publishing"
        )

    latest_export = session.scalar(
        select(MediaAsset)
        .where(
            MediaAsset.workflow_run_id == workflow_run.id,
            MediaAsset.media_kind.in_(["final_export", "video", "rendered_video", "export"]),
        )
        .order_by(MediaAsset.created_at.desc(), MediaAsset.id.desc())
        .limit(1)
    )
    if latest_export is not None and (
        latest_export.id != asset.id
        or (latest_export.checksum_sha256 or "").lower() != actual_sha
    ):
        raise WorkflowStateConflict(
            "STALE_APPROVAL: A newer rendered video exists; re-approve before publishing"
        )

    if expected_artifact_sha256 is not None and expected_artifact_sha256.strip():
        if not actual_sha or expected_artifact_sha256.strip().lower() != actual_sha:
            raise WorkflowStateConflict(
                "STALE_PUBLISH: Approved MP4 checksum does not match; refresh before publishing"
            )

    actual_rev = (
        (asset.metadata_json or {}).get("review_revision")
        if isinstance(asset.metadata_json, dict)
        else None
    )
    if expected_revision is not None and isinstance(actual_rev, int) and expected_revision != actual_rev:
        raise WorkflowStateConflict(
            "STALE_PUBLISH: Approved revision does not match; refresh before publishing"
        )

    return asset


def _step_key_for(target_state: WorkflowState) -> str:
    try:
        return _STEP_KEY_BY_TARGET_STATE[target_state]
    except KeyError as exc:
        raise ValueError(f"No V1 step key is defined for target state '{target_state}'") from exc


_STEP_KEY_BY_TARGET_STATE: dict[WorkflowState, str] = {
    WorkflowState.READY: "brief",
    WorkflowState.QUEUED: "queue",
    WorkflowState.PLANNING: "script",
    WorkflowState.SCRIPTED: "script",
    WorkflowState.STORYBOARDED: "storyboard",
    WorkflowState.ASSETS_READY: "assets",
    WorkflowState.RENDERING: "render",
    WorkflowState.QA_PENDING: "quality_assurance",
    WorkflowState.RENDERED: "quality_assurance",
    WorkflowState.APPROVAL_PENDING: "approval",
    WorkflowState.APPROVED: "approval",
    WorkflowState.PUBLISHING: "publish",
    WorkflowState.PUBLISHED: "publish",
    WorkflowState.RETRY_SCHEDULED: "retry",
    WorkflowState.CANCELED: "cancellation",
    WorkflowState.FAILED: "failure",
}
