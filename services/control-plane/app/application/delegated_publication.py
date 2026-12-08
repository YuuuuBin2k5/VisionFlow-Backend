"""Apply an explicit channel delegation through the canonical publication transaction."""

import uuid
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.application.advance_workflow import AdvanceWorkflow, AdvanceWorkflowCommand, WorkflowStateConflict
from app.application.authorize_organization import AuthorizeOrganization
from app.domain.authorization import Permission
from app.domain.workflow import WorkflowState
from app.infrastructure.membership_repository import SqlAlchemyOrganizationMembershipRepository
from app.infrastructure.models import ChannelProductionSchedule, MediaAsset, PublisherConnection, WorkflowRun, WorkflowStep
from app.infrastructure.workflow_progression_repository import SqlAlchemyWorkflowProgressionRepository
from production.contracts import ProductionRun
from production.delegated_review import delegated_review_evidence

DELEGATED_APPROVAL_STEP = "delegated_publication"


def _current_connection(session, organization_id, delegate):
    schedule = session.get(ChannelProductionSchedule, (organization_id, delegate["profile_id"]), with_for_update=True)
    policy = schedule.publication_policy if schedule else None
    now = session.scalar(select(func.clock_timestamp()))
    if (not policy or not policy.get("enabled") or policy.get("visibility") != "unlisted" or not schedule.next_run_at
            or schedule.version != delegate["schedule_version"]
            or any(policy.get(key) != delegate.get(key) for key in policy)
            or datetime.fromisoformat(policy["expires_at"]) <= now
            or datetime.fromisoformat(delegate["slot_at"]) + timedelta(hours=24) <= now):
        raise PermissionError("Publication delegation changed or expired")
    authorizer = AuthorizeOrganization(SqlAlchemyOrganizationMembershipRepository(session))
    for permission in (Permission.PUBLISH_APPROVE, Permission.PUBLISH_EXECUTE):
        authorizer.require(policy["granted_by"], organization_id, permission)
    connection = session.scalar(select(PublisherConnection).where(
        PublisherConnection.id == uuid.UUID(policy["connection_id"]),
        PublisherConnection.organization_id == organization_id, PublisherConnection.provider == "youtube",
        PublisherConnection.status == "active", PublisherConnection.provider_account_id == policy["channel_id"],
    ).with_for_update(read=True))
    if not connection:
        raise PermissionError("Publication connection is unavailable")
    return connection


def stage_delegated_publication(session: Session, workflow: WorkflowRun, run: ProductionRun, asset: MediaAsset) -> bool:
    delegate = workflow.input_payload.get("publication_delegate")
    if not delegate or workflow.state != WorkflowState.DRAFT:
        return False
    try:
        evidence = delegated_review_evidence(run, asset.metadata_json.get("input_rights"))
    except ValueError:
        return False
    if not evidence or asset.checksum_sha256 != evidence["artifact_sha256"] or not run.script_plan:
        return False
    organization_id = uuid.UUID(run.organization_id)
    try:
        connection = _current_connection(session, organization_id, delegate)
    except PermissionError:
        return False
    title = run.script_plan.title.strip()[:100]
    if not title:
        return False
    credits = list(dict.fromkeys(
        f'{item["attribution"]} · {item["source_url"]} · {item["license_url"]}'
        for item in asset.metadata_json["input_rights"]["visuals"]
    ))
    description = title + "\n\n" + "\n".join(credits)
    if len(description) > 5000:
        return False
    receipt = {**delegate, **evidence, "artifact_id": str(asset.id),
               "metadata": {"title": title, "description": description}, "organization_id": str(organization_id)}
    assessment = run.quality_report.details.get("editorial_assessment")
    if assessment:
        receipt["editorial_assessment"] = {
            "reviewed_by": assessment["reviewed_by"], "recorded_at": assessment["recorded_at"],
        }
    if session.scalar(select(WorkflowStep.id).where(
        WorkflowStep.workflow_run_id == workflow.id, WorkflowStep.step_key == DELEGATED_APPROVAL_STEP,
    )) is not None:
        return False
    session.add(WorkflowStep(workflow_run_id=workflow.id, step_key=DELEGATED_APPROVAL_STEP,
                             state="authorized", output_payload=receipt))
    session.flush()
    workflow.state = WorkflowState.APPROVED
    AdvanceWorkflow(SqlAlchemyWorkflowProgressionRepository(session, commit_on_advance=False)).execute(AdvanceWorkflowCommand(
        organization_id=organization_id, workflow_run_id=workflow.id,
        expected_state=WorkflowState.APPROVED, target_state=WorkflowState.PUBLISHING,
        output_payload={
            "publisher_connection_id": str(connection.id), "publisher_provider": connection.provider,
            "publisher_account_id": connection.provider_account_id, "requested_by_subject": delegate["granted_by"],
            "authorization": DELEGATED_APPROVAL_STEP,
        },
        trace_id=uuid.uuid4().hex,
    ))
    return True


def delegated_publication_step(session, workflow):
    return session.scalar(select(WorkflowStep).where(
        WorkflowStep.workflow_run_id == workflow.id, WorkflowStep.step_key == DELEGATED_APPROVAL_STEP,
        WorkflowStep.state == "authorized",
    ))


def require_delegation_for_transfer(session, workflow, attempt, organization_id, *, transfer_started=False) -> bool:
    step = delegated_publication_step(session, workflow)
    if step is None:
        return True
    receipt = step.output_payload or {}
    if (step.state != "authorized" or receipt.get("organization_id") != str(organization_id)
            or receipt.get("connection_id") != str(attempt.publisher_connection_id)):
        raise PermissionError("Publication delegation does not match the attempt")
    try:
        _current_connection(session, organization_id, receipt)
    except PermissionError:
        if transfer_started:
            return False
        step.state = "revoked"
        attempt.state = "failed"
        attempt.failure_code = "PUBLICATION_DELEGATION_REVOKED"
        attempt.lease_token = None
        attempt.lease_expires_at = None
        workflow.state = WorkflowState.DRAFT
        session.commit()
        return False
    artifact = SqlAlchemyWorkflowProgressionRepository(session)._approved_artifact_payload(workflow)
    if artifact["asset_id"] != receipt["artifact_id"] or artifact["checksum_sha256"] != receipt["artifact_sha256"]:
        raise WorkflowStateConflict("Delegated export has changed")
    return True
