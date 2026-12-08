"""Commit boundary for a Production workflow and its initial dispatch work."""

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import DateTime, cast, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.application.create_short_form import CreateShortFormCommand, IdempotencyKeyConflict
from app.domain.workflow import TERMINAL_STATES
from app.infrastructure.models import RenderJob, VideoProject, WorkflowRun, WorkflowStep
from app.infrastructure.repositories import SqlAlchemyShortFormWorkflowRepository
from production.contracts import ProductionRun, ProductionRunStatus, RenderJobState, StageStatus
from production.execution_intent import execution_stages, validate_resume


DISPATCH_STEP = "production_dispatch"


@dataclass(frozen=True)
class ProductionDispatchClaim:
    snapshot: ProductionRun
    attempt: int
    lease_token: str


class SqlAlchemyProductionWorkflowRepository:
    def __init__(self, session: Session):
        self._session = session
        self._workflows = SqlAlchemyShortFormWorkflowRepository(session)

    def accept(self, command: CreateShortFormCommand, snapshot: ProductionRun) -> uuid.UUID:
        """Stage acceptance in the caller's transaction. No provider work is started."""
        if not snapshot.execution_intent or snapshot.organization_id != str(command.organization_id):
            raise ValueError("Production intake requires an organization-bound execution intent")
        execution_stages(snapshot)
        digest = hashlib.sha256(json.dumps({
            "command": {
                "title": command.title, "brief": command.brief, "format_profile": command.format_profile,
                "timezone": command.timezone, "input_payload": command.input_payload,
                "prompt_manifest": command.prompt_manifest,
            },
            "intent": snapshot.execution_intent.model_dump(mode="json"),
        }, sort_keys=True).encode()).hexdigest()
        try:
            with self._session.begin_nested():
                workflow, created = self._workflows._create_or_get_initial_run_in_transaction(command)
                if created:
                    initial = snapshot.model_copy(deep=True)
                    initial.id = str(workflow.id)
                    initial.video_project_id = str(workflow.project_id)
                    for stage in initial.stages:
                        stage.run_id = initial.id
                    self._session.add(WorkflowStep(
                        workflow_run_id=workflow.id, step_key=DISPATCH_STEP, state="pending",
                        input_payload={"fingerprint": digest, "snapshot": initial.model_dump(mode="json")},
                    ))
                    self._session.flush()
                    return workflow.id
        except IntegrityError:
            workflow = self._workflows._find_by_idempotency_key(command.idempotency_key, command.organization_id)
            if workflow is None:
                if self._workflows._find_any_by_idempotency_key(command.idempotency_key):
                    raise IdempotencyKeyConflict("Production command key conflict") from None
                raise

        step = self._session.scalar(select(WorkflowStep).where(
            WorkflowStep.workflow_run_id == workflow.id, WorkflowStep.step_key == DISPATCH_STEP,
        ))
        if step is None or step.input_payload.get("fingerprint") != digest:
            raise IdempotencyKeyConflict("Production command key conflict")
        return workflow.id

    def claim(self, *, lease_seconds: int = 180, allow_remote_render: bool = True) -> ProductionDispatchClaim | None:
        """Claim one pending or expired dispatch. Caller commits before executing."""
        lease = self._lease_duration(lease_seconds)
        rows = self._dispatch_rows().where(WorkflowRun.state.not_in(TERMINAL_STATES))
        if not allow_remote_render:
            requires_remote = WorkflowStep.input_payload["snapshot"]["request"]["overrides"]["require_remote_render"]
            rows = rows.where(requires_remote.astext.is_distinct_from("true"))
        while True:
            row = self._session.execute(
                rows
                .where(or_(
                    WorkflowStep.state == "pending",
                    (WorkflowStep.state == "running")
                    & (cast(WorkflowStep.output_payload["lease_until"].astext, DateTime(timezone=True))
                       <= func.clock_timestamp()),
                ))
                .order_by(WorkflowStep.created_at, WorkflowStep.id)
                .limit(1)
                .with_for_update(of=WorkflowStep, skip_locked=True)
            ).first()
            if row is None:
                return None
            step, organization_id, _ = row
            receipt = step.output_payload or {}
            try:
                snapshot = ProductionRun.model_validate(receipt.get("checkpoint", step.input_payload["snapshot"]))
                if snapshot.id != str(step.workflow_run_id) or snapshot.organization_id != str(organization_id):
                    raise ValueError("Dispatch checkpoint identity mismatch")
                validate_resume(snapshot)
            except (KeyError, ValueError):
                step.state = "reconciliation_required"
                self._session.flush()
                continue
            token = uuid.uuid4().hex
            step.state = "running"
            step.attempt_count += 1
            step.output_payload = {**receipt, "lease_token": token, "lease_until": (self._now() + lease).isoformat()}
            self._session.flush()
            return ProductionDispatchClaim(snapshot, step.attempt_count, token)

    def checkpoint(
        self, claim: ProductionDispatchClaim, snapshot: ProductionRun, *, lease_seconds: int = 180,
        finished: bool = False,
    ) -> None:
        """Write a checkpoint or renew a lease using the same fenced attempt."""
        lease = self._lease_duration(lease_seconds)
        step, organization_id, receipt, now = self._lock_dispatch(claim)
        accepted = ProductionRun.model_validate(step.input_payload["snapshot"])
        if (snapshot.id != str(step.workflow_run_id) or snapshot.organization_id != str(organization_id)
                or snapshot.execution_intent != accepted.execution_intent
                or snapshot.review_revision != accepted.review_revision):
            raise ValueError("Production checkpoint does not match the leased execution")
        selected = execution_stages(snapshot)
        checkpoint = snapshot.model_dump(mode="json")
        if snapshot.render_artifact:
            checkpoint["render_artifact"]["internal_file_path"] = snapshot.render_artifact.internal_file_path
        if finished:
            statuses = {stage.stage_name: stage for stage in snapshot.stages}
            handoff = statuses.get("render_handoff")
            dispatched = (
                handoff is not None and handoff.status == StageStatus.COMPLETED
                and bool((handoff.output_json or {}).get("remote_job_id"))
            )
            if snapshot.status in {ProductionRunStatus.FAILED, ProductionRunStatus.CANCELLED}:
                step.state = "failed"
            elif dispatched or all(
                name in statuses and statuses[name].status in {StageStatus.COMPLETED, StageStatus.SKIPPED}
                for name in selected
            ):
                step.state = "completed"
            else:
                raise ValueError("Cannot complete a dispatch with unfinished stages")
        step.output_payload = {**receipt, "checkpoint": checkpoint, "lease_until": (now + lease).isoformat()}
        self._session.flush()

    def authorize_render_handoff(self, claim: ProductionDispatchClaim, snapshot: ProductionRun) -> None:
        step, org_id, receipt, _ = self._lock_dispatch(claim)
        saved = ProductionRun.model_validate(receipt["checkpoint"])
        active = next((stage for stage in saved.stages if stage.stage_name == "render_handoff"), None)
        submitted = next((stage for stage in snapshot.stages if stage.stage_name == "render_handoff"), None)
        if (
            snapshot.id != str(step.workflow_run_id) or snapshot.organization_id != str(org_id)
            or snapshot.review_revision != saved.review_revision or snapshot.execution_intent != saved.execution_intent
            or snapshot.editor_plan is None or snapshot.editor_plan != saved.editor_plan
            or active is None or submitted is None or active.status != StageStatus.RUNNING
            or not active.attempt_id or active.attempt_id != submitted.attempt_id
        ):
            raise PermissionError("Render handoff does not match the leased checkpoint")

    def get_snapshot(self, organization_id: uuid.UUID, workflow_id: uuid.UUID) -> ProductionRun | None:
        row = self._session.execute(self._dispatch_rows().where(
            VideoProject.organization_id == organization_id, WorkflowRun.id == workflow_id,
        )).one_or_none()
        return self._project(row[0]) if row else None

    def list_snapshots(self, organization_id: uuid.UUID, limit: int) -> list[ProductionRun]:
        rows = self._session.execute(self._dispatch_rows().where(
            VideoProject.organization_id == organization_id,
        ).order_by(WorkflowStep.created_at.desc(), WorkflowStep.id.desc()).limit(limit))
        return [self._project(row[0]) for row in rows]

    def recent_scheduled_angles(self, organization_id: uuid.UUID, profile_id: str) -> list[str]:
        checkpoint = WorkflowStep.output_payload["checkpoint"]
        angle = checkpoint["story_plan"]["angle"].astext
        return list(self._session.scalars(
            select(angle).join(WorkflowRun, WorkflowRun.id == WorkflowStep.workflow_run_id)
            .join(VideoProject, VideoProject.id == WorkflowRun.project_id)
            .where(VideoProject.organization_id == organization_id, WorkflowStep.step_key == DISPATCH_STEP,
                   WorkflowRun.input_payload["channel_schedule_profile"].astext == profile_id,
                   angle.is_not(None), func.btrim(angle) != "")
            .order_by(WorkflowStep.created_at.desc(), WorkflowStep.id.desc()).limit(7)
        ))

    def scheduled_work_attention_code(self, organization_id: uuid.UUID, workflow_id: uuid.UUID) -> str | None:
        """Project an owned scheduled run's dispatch/render state into a schedule attention code."""
        dispatch_state = self._session.scalar(
            select(WorkflowStep.state)
            .join(WorkflowRun, WorkflowRun.id == WorkflowStep.workflow_run_id)
            .join(VideoProject, VideoProject.id == WorkflowRun.project_id)
            .where(
                WorkflowRun.id == workflow_id,
                VideoProject.organization_id == organization_id,
                WorkflowStep.step_key == DISPATCH_STEP,
            )
        )
        if dispatch_state in {"pending", "running"}:
            return "PRIOR_PRODUCTION_IN_PROGRESS"
        if dispatch_state == "reconciliation_required":
            return "PRIOR_PRODUCTION_REQUIRES_RECONCILIATION"
        render = (
            select(RenderJob.id)
            .join(WorkflowRun, cast(WorkflowRun.id, RenderJob.run_id.type) == RenderJob.run_id)
            .join(VideoProject, VideoProject.id == WorkflowRun.project_id)
            .where(
                WorkflowRun.id == workflow_id,
                VideoProject.organization_id == organization_id,
                RenderJob.status.in_(tuple(
                    state.value for state in RenderJobState if state not in {RenderJobState.COMPLETED, RenderJobState.FAILED}
                )),
            )
        )
        return "PRIOR_PRODUCTION_IN_PROGRESS" if self._session.scalar(select(render.exists())) else None

    @staticmethod
    def _project(step: WorkflowStep) -> ProductionRun:
        run = ProductionRun.model_validate((step.output_payload or {}).get("checkpoint") or step.input_payload["snapshot"])
        if step.state == "reconciliation_required":
            run.status = ProductionRunStatus.FAILED
            run.error_message = "EXECUTION_OUTCOME_UNRESOLVED: Đối soát lượt thực thi trước khi thử lại."
        return run

    def _lock_dispatch(self, claim: ProductionDispatchClaim):
        workflow_id = uuid.UUID(claim.snapshot.id)
        row = self._session.execute(
            self._dispatch_rows()
            .where(WorkflowStep.workflow_run_id == workflow_id)
            .with_for_update(of=(WorkflowStep, WorkflowRun))
        ).one_or_none()
        if row is None:
            raise PermissionError("Production dispatch is unavailable")
        step, organization_id, workflow_state = row
        receipt = step.output_payload or {}
        now = self._now()
        if (
            workflow_state in TERMINAL_STATES or step.state != "running" or step.attempt_count != claim.attempt
            or receipt.get("lease_token") != claim.lease_token
            or datetime.fromisoformat(receipt["lease_until"]) <= now
        ):
            raise PermissionError("Production dispatch lease lost")
        return step, organization_id, receipt, now

    @staticmethod
    def _dispatch_rows():
        return (
            select(WorkflowStep, VideoProject.organization_id, WorkflowRun.state)
            .join(WorkflowRun, WorkflowRun.id == WorkflowStep.workflow_run_id)
            .join(VideoProject, VideoProject.id == WorkflowRun.project_id)
            .where(WorkflowStep.step_key == DISPATCH_STEP)
            .execution_options(populate_existing=True)
        )

    @staticmethod
    def _lease_duration(seconds: int) -> timedelta:
        if not 1 <= seconds <= 3600:
            raise ValueError("Production dispatch lease must be between 1 and 3600 seconds")
        return timedelta(seconds=seconds)

    def _now(self) -> datetime:
        return self._session.scalar(select(func.clock_timestamp()))
