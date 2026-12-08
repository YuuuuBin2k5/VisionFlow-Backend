from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.orm import Session

from app.application.publish_outbox import PendingOutboxEvent
from app.application.youtube_upload_session import UPLOAD_SESSION_STEP
from app.infrastructure.models import OutboxEvent, PublicationAttempt, WorkflowRun, WorkflowStep

PUBLICATION_REQUESTED = "visionflow.publication_attempt.requested.v1"
PUBLICATION_REDELIVERY_DELAY = timedelta(minutes=30)


class SqlAlchemyOutboxRepository:
    """Claims events with PostgreSQL row locks; safe for multiple relay replicas."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def claim_pending(self, limit: int) -> list[PendingOutboxEvent]:
        # Re-advertise a notification when the claim endpoint can safely
        # issue a new lease or resume an already recorded upload session.
        now = datetime.now(timezone.utc)
        session_receipt = select(WorkflowStep.id).where(
            WorkflowStep.workflow_run_id == WorkflowRun.id,
            WorkflowStep.step_key == func.concat(UPLOAD_SESSION_STEP, ":", PublicationAttempt.id),
        )
        expired_lease = and_(PublicationAttempt.lease_token.is_not(None),
                             PublicationAttempt.lease_expires_at <= now)
        recoverable_production = exists().where(
            PublicationAttempt.id == OutboxEvent.aggregate_id,
            PublicationAttempt.workflow_run_id == WorkflowRun.id,
            or_(
                and_(PublicationAttempt.state == "requested", PublicationAttempt.lease_token.is_(None),
                     PublicationAttempt.lease_expires_at.is_(None), ~session_receipt.exists()),
                and_(PublicationAttempt.state == "claimed", expired_lease, ~session_receipt.exists()),
                and_(PublicationAttempt.state == "uploading", expired_lease,
                     session_receipt.where(WorkflowStep.state == "recorded").exists()),
            ),
            PublicationAttempt.failure_code.is_(None),
            PublicationAttempt.external_video_id.is_(None),
            PublicationAttempt.external_url.is_(None),
            WorkflowRun.state == "PUBLISHING",
            WorkflowRun.input_payload.contains({"production_intake": True}),
        )
        redelivery_due = and_(
            OutboxEvent.aggregate_type == "publication_attempt",
            OutboxEvent.event_type == PUBLICATION_REQUESTED,
            OutboxEvent.published_at <= now - PUBLICATION_REDELIVERY_DELAY,
            recoverable_production,
        )
        rows = list(
            self._session.scalars(
                select(OutboxEvent)
                .where(or_(OutboxEvent.published_at.is_(None), redelivery_due))
                .order_by(func.coalesce(OutboxEvent.published_at, OutboxEvent.created_at), OutboxEvent.id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )
        return [
            PendingOutboxEvent(
                id=row.id,
                aggregate_type=row.aggregate_type,
                aggregate_id=row.aggregate_id,
                event_type=row.event_type,
                payload=row.payload,
                trace_id=row.trace_id,
            )
            for row in rows
        ]

    def mark_published(self, event_id: uuid.UUID) -> None:
        row = self._session.get(OutboxEvent, event_id)
        if row is None:
            return
        row.published_at = datetime.now(timezone.utc)
        # The relay commits the complete claimed batch after all Redis writes.
        # This keeps its row locks until the batch finishes and avoids another
        # replica claiming a later event halfway through this pass.
        self._session.flush()

    def requeue_unstarted_publication(self, attempt_id: uuid.UUID) -> uuid.UUID:
        """Requeue a lost notification after an operator verifies the recovery point."""
        attempt = self._session.get(PublicationAttempt, attempt_id, with_for_update=True)
        if (attempt is None or attempt.state != "requested" or attempt.lease_token is not None
                or attempt.lease_expires_at is not None or attempt.failure_code is not None
                or attempt.external_video_id is not None or attempt.external_url is not None):
            raise ValueError("Publication attempt is not eligible for outbox recovery")
        workflow = self._session.get(WorkflowRun, attempt.workflow_run_id)
        if (workflow is None or workflow.state != "PUBLISHING"
                or (workflow.input_payload or {}).get("production_intake") is not True):
            raise ValueError("Workflow is not an active Production publication")
        if self._session.scalar(select(WorkflowStep.id).where(
            WorkflowStep.workflow_run_id == workflow.id,
            WorkflowStep.step_key == f"{UPLOAD_SESSION_STEP}:{attempt.id}",
        )) is not None:
            raise ValueError("Publication already has an upload session receipt")
        event = self._session.scalars(select(OutboxEvent).where(
            OutboxEvent.aggregate_type == "publication_attempt",
            OutboxEvent.aggregate_id == attempt.id,
            OutboxEvent.event_type == PUBLICATION_REQUESTED,
        ).with_for_update()).one_or_none()
        if event is None:
            raise ValueError("Publication outbox event is missing")
        event.published_at = None
        return event.id
