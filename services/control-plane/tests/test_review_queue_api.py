from __future__ import annotations

import os
import sys
import unittest
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sqlalchemy.exc import IntegrityError


SERVICE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVICE_ROOT))


class _Rows:
    def __init__(self, rows: list[tuple[object, object]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[object, object]]:
        return self._rows


class _Session:
    def __init__(self, rows: list[tuple[object, object]]) -> None:
        self._rows = rows
        self.query = None

    def execute(self, query: object) -> _Rows:
        self.query = query
        return _Rows(self._rows)


class ReviewQueueApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.organization_id = uuid.uuid4()
        self.workflow_run_id = uuid.uuid4()
        self.project_id = uuid.uuid4()
        self.environment = {
            "DATABASE_URL": "postgresql+psycopg://placeholder:placeholder@localhost:5432/visionflow?sslmode=require"
        }

    def test_returns_only_the_minimal_review_projection_after_tenant_authorization(self) -> None:
        with patch.dict(os.environ, self.environment, clear=True):
            from app.core.oidc import VerifiedIdentity
            from app.routers.workflows import list_review_queue

        row = SimpleNamespace(
            workflow_run_id=self.workflow_run_id,
            project_id=self.project_id,
            title="Vertical launch",
            state="APPROVAL_PENDING",
            created_at=datetime(2026, 7, 16, tzinfo=UTC),
        )
        session = _Session([row])
        identity = VerifiedIdentity("oidc|reviewer", None, None)

        with patch("app.routers.workflows.AuthorizeOrganization") as authorize:
            response = list_review_queue(self.organization_id, 50, identity, session)

        self.assertEqual(1, len(response.items))
        self.assertEqual(self.workflow_run_id, response.items[0].workflow_run_id)
        self.assertEqual("Vertical launch", response.items[0].title)
        self.assertEqual("workflow:view", authorize.return_value.require.call_args.args[2].value)
        self.assertIsNotNone(session.query)

    def test_lists_active_workflows_with_failure_visibility_after_tenant_authorization(self) -> None:
        with patch.dict(os.environ, self.environment, clear=True):
            from app.core.oidc import VerifiedIdentity
            from app.routers.workflows import list_workflows

        row = SimpleNamespace(
            workflow_run_id=self.workflow_run_id,
            project_id=self.project_id,
            title="Recoverable short render",
            state="FAILED",
            failure_code="RENDER_FAILED",
            created_at=datetime(2026, 7, 16, tzinfo=UTC),
            updated_at=datetime(2026, 7, 16, 1, tzinfo=UTC),
        )
        session = _Session([row])
        identity = VerifiedIdentity("oidc|operator", None, None)

        with patch("app.routers.workflows.AuthorizeOrganization") as authorize:
            response = list_workflows(self.organization_id, 50, True, identity, session)

        self.assertEqual(1, len(response.items))
        self.assertEqual("FAILED", response.items[0].state)
        self.assertEqual("RENDER_FAILED", response.items[0].failure_code)
        self.assertEqual("workflow:view", authorize.return_value.require.call_args.args[2].value)

    def test_rejects_unreadable_organization_before_listing_workflows(self) -> None:
        with patch.dict(os.environ, self.environment, clear=True):
            from app.core.oidc import VerifiedIdentity
            from app.routers.workflows import list_workflows
            from fastapi import HTTPException

        session = _Session([])
        with patch("app.routers.workflows.AuthorizeOrganization") as authorize:
            authorize.return_value.require.side_effect = PermissionError("denied")
            with self.assertRaises(HTTPException) as raised:
                list_workflows(self.organization_id, 50, True, VerifiedIdentity("oidc|blocked", None, None), session)

        self.assertEqual(403, raised.exception.status_code)
        self.assertIsNone(session.query)

    def test_rejects_unreadable_organization_before_querying(self) -> None:
        with patch.dict(os.environ, self.environment, clear=True):
            from app.core.oidc import VerifiedIdentity
            from app.routers.workflows import list_review_queue
            from fastapi import HTTPException

        session = _Session([])
        with patch("app.routers.workflows.AuthorizeOrganization") as authorize:
            authorize.return_value.require.side_effect = PermissionError("denied")
            with self.assertRaises(HTTPException) as raised:
                list_review_queue(self.organization_id, 50, VerifiedIdentity("oidc|blocked", None, None), session)

        self.assertEqual(403, raised.exception.status_code)
        self.assertIsNone(session.query)

    def test_only_accepts_a_youtube_publish_failure_for_retry(self) -> None:
        with patch.dict(os.environ, self.environment, clear=True):
            from app.routers.workflows import _is_youtube_publish_failure

        self.assertTrue(
            _is_youtube_publish_failure(
                SimpleNamespace(output_payload={"provider": "youtube", "failure_code": "UPLOAD_FAILED"})
            )
        )
        self.assertFalse(
            _is_youtube_publish_failure(
                SimpleNamespace(output_payload={"provider": "render", "failure_code": "RENDER_FAILED"})
            )
        )
        self.assertFalse(_is_youtube_publish_failure(None))

    def test_successful_retry_recovers_failed_workflow_as_published(self) -> None:
        with patch.dict(os.environ, self.environment, clear=True):
            from app.routers.workflows import _mark_workflow_publication_succeeded

        workflow = SimpleNamespace(
            state="FAILED",
            failure_code="YOUTUBE_UPLOAD_FAILED",
            failure_detail="provider error",
        )

        _mark_workflow_publication_succeeded(workflow)

        self.assertEqual("PUBLISHED", workflow.state)
        self.assertIsNone(workflow.failure_code)
        self.assertIsNone(workflow.failure_detail)

    def test_rejects_a_second_retry_while_the_first_is_active(self) -> None:
        with patch.dict(os.environ, self.environment, clear=True):
            from app.core.oidc import VerifiedIdentity
            from app.routers.workflows import CreatePublicationAttemptRequest, create_publication_attempt
            from app.domain.workflow import WorkflowState
            from fastapi import HTTPException

        workflow = SimpleNamespace(state=WorkflowState.FAILED.value)
        connection = SimpleNamespace(id=uuid.uuid4())
        failure = SimpleNamespace(output_payload={"provider": "youtube", "failure_code": "UPLOAD_FAILED"})
        active_attempt = SimpleNamespace(id=uuid.uuid4(), state="claimed")
        session = MagicMock()
        session.scalar.side_effect = [workflow, connection, failure, active_attempt]

        with patch("app.routers.workflows.AuthorizeOrganization"), patch("app.routers.workflows.verify_approved_export_for_publish"):
            with self.assertRaises(HTTPException) as raised:
                create_publication_attempt(
                    self.workflow_run_id,
                    CreatePublicationAttemptRequest(
                        organization_id=self.organization_id,
                        publisher_connection_id=connection.id,
                    ),
                    VerifiedIdentity("local|operator", None, None),
                    session,
                )

        self.assertEqual(409, raised.exception.status_code)
        self.assertEqual("PUBLICATION_ATTEMPT_ALREADY_ACTIVE", raised.exception.detail)
        session.add.assert_not_called()

    def test_reactivates_an_existing_pending_retry_without_creating_a_duplicate(self) -> None:
        with patch.dict(os.environ, self.environment, clear=True):
            from app.core.oidc import VerifiedIdentity
            from app.domain.workflow import WorkflowState
            from app.routers.workflows import CreatePublicationAttemptRequest, create_publication_attempt
            from fastapi import BackgroundTasks

        connection = SimpleNamespace(id=uuid.uuid4())
        pending_attempt = SimpleNamespace(
            id=uuid.uuid4(),
            workflow_run_id=self.workflow_run_id,
            publisher_connection_id=connection.id,
            attempt_number=2,
            state="pending",
            failure_code=None,
            external_url=None,
            external_video_id=None,
        )
        session = MagicMock()
        session.scalar.side_effect = [
            SimpleNamespace(state=WorkflowState.FAILED.value),
            connection,
            SimpleNamespace(output_payload={"provider": "youtube", "failure_code": "UPLOAD_FAILED"}),
            pending_attempt,
        ]
        background_tasks = BackgroundTasks()

        with patch("app.routers.workflows.AuthorizeOrganization"), patch("app.routers.workflows.verify_approved_export_for_publish"):
            response = create_publication_attempt(
                self.workflow_run_id,
                CreatePublicationAttemptRequest(
                    organization_id=self.organization_id,
                    publisher_connection_id=connection.id,
                ),
                VerifiedIdentity("local|operator", None, None),
                session,
                background_tasks,
            )

        self.assertEqual(pending_attempt.id, response.id)
        self.assertEqual("pending", response.state)
        self.assertEqual(1, len(background_tasks.tasks))
        session.add.assert_not_called()

    def test_new_retry_is_scheduled_for_control_plane_background_execution(self) -> None:
        with patch.dict(os.environ, self.environment, clear=True):
            from app.core.oidc import VerifiedIdentity
            from app.domain.workflow import WorkflowState
            from app.routers.workflows import CreatePublicationAttemptRequest, create_publication_attempt
            from fastapi import BackgroundTasks

        connection = SimpleNamespace(id=uuid.uuid4())
        session = MagicMock()
        session.scalar.side_effect = [
            SimpleNamespace(state=WorkflowState.FAILED.value),
            connection,
            SimpleNamespace(output_payload={"provider": "youtube", "failure_code": "UPLOAD_FAILED"}),
            None,
        ]
        session.scalars.return_value = []
        def assign_id(row: object) -> None:
            if getattr(row, "id", None) is None:
                row.id = uuid.uuid4()
        session.add.side_effect = assign_id
        background_tasks = BackgroundTasks()

        with patch("app.routers.workflows.AuthorizeOrganization"), patch("app.routers.workflows.verify_approved_export_for_publish"):
            response = create_publication_attempt(
                self.workflow_run_id,
                CreatePublicationAttemptRequest(
                    organization_id=self.organization_id,
                    publisher_connection_id=connection.id,
                ),
                VerifiedIdentity("local|operator", None, None),
                session,
                background_tasks,
            )

        self.assertEqual("pending", response.state)
        self.assertEqual(1, len(background_tasks.tasks))
        session.commit.assert_called_once()

    def test_rejects_retry_while_the_previous_upload_outcome_is_unknown(self) -> None:
        with patch.dict(os.environ, self.environment, clear=True):
            from app.core.oidc import VerifiedIdentity
            from app.domain.workflow import WorkflowState
            from app.routers.workflows import CreatePublicationAttemptRequest, create_publication_attempt
            from fastapi import HTTPException

        connection = SimpleNamespace(id=uuid.uuid4())
        session = MagicMock()
        session.scalar.side_effect = [
            SimpleNamespace(state=WorkflowState.FAILED.value),
            connection,
            SimpleNamespace(output_payload={"provider": "youtube", "failure_code": "UPLOAD_FAILED"}),
            SimpleNamespace(id=uuid.uuid4(), state="uploading"),
        ]
        with patch("app.routers.workflows.AuthorizeOrganization"), patch("app.routers.workflows.verify_approved_export_for_publish"):
            with self.assertRaises(HTTPException) as raised:
                create_publication_attempt(
                    self.workflow_run_id,
                    CreatePublicationAttemptRequest(organization_id=self.organization_id, publisher_connection_id=connection.id),
                    VerifiedIdentity("local|operator", None, None),
                    session,
                )
        self.assertEqual(409, raised.exception.status_code)

    def test_operator_can_reconcile_an_uncertain_upload_as_published(self) -> None:
        with patch.dict(os.environ, self.environment, clear=True):
            from app.application.advance_workflow import WorkflowTransitionResult
            from app.core.oidc import VerifiedIdentity
            from app.domain.workflow import WorkflowState
            from app.routers.workflows import ReconcilePublishedAttemptRequest, reconcile_published_attempt

        connection_id = uuid.uuid4()
        attempt = SimpleNamespace(
            state="uploading", publisher_connection_id=connection_id,
            external_video_id=None, external_url=None, failure_code=None,
            lease_token="lease", lease_expires_at=object(),
        )
        session = MagicMock()
        session.scalar.side_effect = [SimpleNamespace(state=WorkflowState.PUBLISHING.value), attempt]
        result = WorkflowTransitionResult(self.workflow_run_id, WorkflowState.PUBLISHED, True)
        with patch("app.routers.workflows.AuthorizeOrganization"), patch("app.routers.workflows.AdvanceWorkflow") as advance:
            advance.return_value.execute.return_value = result
            response = reconcile_published_attempt(
                self.workflow_run_id,
                uuid.uuid4(),
                ReconcilePublishedAttemptRequest(
                    organization_id=self.organization_id,
                    video_id="youtube-video-1",
                    video_url="https://www.youtube.com/watch?v=youtube-video-1",
                ),
                VerifiedIdentity("local|operator", None, None),
                session,
            )
        self.assertEqual(WorkflowState.PUBLISHED.value, response.state)
        self.assertEqual("succeeded", attempt.state)
        self.assertEqual("youtube-video-1", attempt.external_video_id)

    def test_maps_database_uniqueness_race_to_a_safe_conflict(self) -> None:
        with patch.dict(os.environ, self.environment, clear=True):
            from app.core.oidc import VerifiedIdentity
            from app.domain.workflow import WorkflowState
            from app.routers.workflows import CreatePublicationAttemptRequest, create_publication_attempt
            from fastapi import HTTPException

        connection = SimpleNamespace(id=uuid.uuid4())
        session = MagicMock()
        session.scalar.side_effect = [
            SimpleNamespace(state=WorkflowState.FAILED.value),
            connection,
            SimpleNamespace(output_payload={"provider": "youtube", "failure_code": "UPLOAD_FAILED"}),
            None,
        ]
        session.scalars.return_value = []
        session.commit.side_effect = IntegrityError("insert", {}, Exception("unique index"))

        with patch("app.routers.workflows.AuthorizeOrganization"), patch("app.routers.workflows.verify_approved_export_for_publish"):
            with self.assertRaises(HTTPException) as raised:
                create_publication_attempt(
                    self.workflow_run_id,
                    CreatePublicationAttemptRequest(
                        organization_id=self.organization_id,
                        publisher_connection_id=connection.id,
                    ),
                    VerifiedIdentity("local|operator", None, None),
                    session,
                )

        self.assertEqual(409, raised.exception.status_code)
        self.assertEqual("PUBLICATION_ATTEMPT_ALREADY_ACTIVE", raised.exception.detail)
        session.rollback.assert_called_once()

    def test_rejects_retry_when_approval_revoked_or_artifact_stale(self) -> None:
        with patch.dict(os.environ, self.environment, clear=True):
            from app.application.advance_workflow import WorkflowStateConflict
            from app.core.oidc import VerifiedIdentity
            from app.domain.workflow import WorkflowState
            from app.routers.workflows import CreatePublicationAttemptRequest, create_publication_attempt
            from fastapi import HTTPException

        connection = SimpleNamespace(id=uuid.uuid4())
        session = MagicMock()
        session.scalar.side_effect = [
            SimpleNamespace(state=WorkflowState.FAILED.value, input_payload={}),
            connection,
            SimpleNamespace(output_payload={"provider": "youtube", "failure_code": "UPLOAD_FAILED"}),
        ]
        with patch("app.routers.workflows.AuthorizeOrganization"), patch(
            "app.routers.workflows.verify_approved_export_for_publish",
            side_effect=WorkflowStateConflict("STALE_APPROVAL: Rendered MP4 changed after approval; re-approve before publishing"),
        ):
            with self.assertRaises(HTTPException) as raised:
                create_publication_attempt(
                    self.workflow_run_id,
                    CreatePublicationAttemptRequest(
                        organization_id=self.organization_id,
                        publisher_connection_id=connection.id,
                        expected_revision=2,
                        expected_artifact_sha256="b" * 64,
                    ),
                    VerifiedIdentity("local|operator", None, None),
                    session,
                )
        self.assertEqual(409, raised.exception.status_code)
        self.assertIn("STALE_APPROVAL", raised.exception.detail)
        session.add.assert_not_called()


if __name__ == "__main__":
    unittest.main()
