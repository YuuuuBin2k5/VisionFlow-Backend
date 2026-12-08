from __future__ import annotations

import os
import sys
import unittest
import uuid
from pathlib import Path

from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker


SERVICE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVICE_ROOT))

from alembic import command as alembic_command  # noqa: E402
from alembic.config import Config  # noqa: E402
from app.application.request_legacy_job import (  # noqa: E402
    LegacyJobRequestConflict,
    RequestLegacyJobCommand,
)
from app.domain.workflow import WorkflowState  # noqa: E402
from app.infrastructure.legacy_job_request_repository import SqlAlchemyLegacyJobRequestRepository  # noqa: E402
from app.infrastructure.models import (  # noqa: E402
    CommandReceipt,
    Organization,
    OutboxEvent,
    VideoProject,
    WorkflowRun,
    WorkflowStep,
)


class LegacyJobRequestRepositoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from sqlalchemy.engine import make_url

        raw_url = os.getenv("VISIONFLOW_TEST_POSTGRES_URL")
        if not raw_url:
            raise unittest.SkipTest("Set VISIONFLOW_TEST_POSTGRES_URL to an isolated localhost PostgreSQL database")
        parsed = make_url(raw_url)
        if parsed.get_backend_name() != "postgresql" or parsed.host not in {"127.0.0.1", "localhost", "::1"}:
            raise AssertionError("VISIONFLOW_TEST_POSTGRES_URL must target localhost")
        cls.raw_url = raw_url

    def setUp(self) -> None:
        from unittest.mock import patch

        self.schema = f"vf_legacy_job_{uuid.uuid4().hex}"
        sep = "&" if "?" in self.raw_url else "?"
        self.db_url = f"{self.raw_url}{sep}options=-csearch_path={self.schema}"
        self.env_patcher = patch.dict(
            os.environ,
            {
                "VISIONFLOW_ALLOW_INSECURE_DB": "true",
                "DATABASE_URL": self.db_url,
                "MIGRATION_DATABASE_URL": self.db_url,
            },
        )
        self.env_patcher.start()
        self.addCleanup(self.env_patcher.stop)

        admin = create_engine(self.raw_url)
        with admin.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{self.schema}"'))
        admin.dispose()

        alembic_cfg = Config(str(SERVICE_ROOT / "alembic.ini"))
        alembic_cfg.set_main_option("script_location", str(SERVICE_ROOT / "alembic"))
        alembic_cfg.set_main_option("sqlalchemy.url", self.db_url)
        alembic_command.upgrade(alembic_cfg, "head")

        self.engine = create_engine(self.db_url)
        self.Session = sessionmaker(bind=self.engine)
        self.session = self.Session()

        def _cleanup_schema() -> None:
            self.session.close()
            self.engine.dispose()
            drop_engine = create_engine(self.raw_url)
            with drop_engine.begin() as conn:
                conn.execute(text(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE'))
            drop_engine.dispose()

        self.addCleanup(_cleanup_schema)
        self.organization = Organization(slug=f"org-{uuid.uuid4().hex[:8]}", name="Test organization")
        self.session.add(self.organization)
        self.session.flush()
        self.project = VideoProject(organization_id=self.organization.id, title="Test", brief="Brief")
        self.session.add(self.project)
        self.session.flush()
        self.run = WorkflowRun(
            project_id=self.project.id,
            state=WorkflowState.READY.value,
            idempotency_key=f"create-{uuid.uuid4().hex}",
        )
        self.session.add(self.run)
        self.session.commit()

    def tearDown(self) -> None:
        self.session.close()

    def test_atomically_queues_run_and_writes_canonical_legacy_request_event(self) -> None:
        command = self._command()
        result = SqlAlchemyLegacyJobRequestRepository(self.session).request(command)

        self.assertTrue(result.changed)
        self.assertEqual(WorkflowState.QUEUED, result.state)
        verification = self.Session()
        run = verification.get(WorkflowRun, self.run.id)
        self.assertEqual(WorkflowState.QUEUED.value, run.state)
        event = verification.get(OutboxEvent, result.event_id)
        self.assertIsNotNone(event)
        self.assertEqual("visionflow.legacy_job.requested.v1", event.event_type)
        self.assertEqual(str(result.event_id), event.payload["event_id"])
        self.assertEqual(str(command.source_command_id), event.payload["source_command_id"])
        self.assertEqual(str(self.organization.id), event.payload["organization_id"])
        self.assertEqual(str(self.run.id), event.payload["workflow_run_id"])
        self.assertEqual(1, event.payload["event_version"])
        self.assertEqual("Test", event.payload["intake"]["title"])
        self.assertEqual("Brief", event.payload["intake"]["brief"])
        self.assertEqual("short_vertical", event.payload["intake"]["format_profile"])
        queue_step = verification.scalar(
            select(WorkflowStep).where(WorkflowStep.workflow_run_id == self.run.id, WorkflowStep.step_key == "queue")
        )
        self.assertEqual(1, queue_step.attempt_count)
        receipt = verification.scalar(select(CommandReceipt).where(CommandReceipt.idempotency_key == str(command.source_command_id)))
        self.assertEqual(str(result.event_id), receipt.result_payload["event_id"])
        verification.close()

    def test_identical_source_command_replays_without_extra_event(self) -> None:
        command = self._command()
        repository = SqlAlchemyLegacyJobRequestRepository(self.session)
        first = repository.request(command)
        replay = repository.request(command)
        self.assertTrue(first.changed)
        self.assertFalse(replay.changed)
        self.assertEqual(first.event_id, replay.event_id)
        verification = self.Session()
        events = verification.scalars(
            select(OutboxEvent).where(OutboxEvent.event_type == "visionflow.legacy_job.requested.v1")
        ).all()
        self.assertEqual(1, len(events))
        verification.close()

    def test_source_command_cannot_be_reused_for_another_workflow(self) -> None:
        command = self._command()
        repository = SqlAlchemyLegacyJobRequestRepository(self.session)
        repository.request(command)
        second_run = WorkflowRun(
            project_id=self.project.id,
            state=WorkflowState.READY.value,
            idempotency_key=f"create-{uuid.uuid4().hex}",
        )
        self.session.add(second_run)
        self.session.commit()
        conflicting = RequestLegacyJobCommand(
            organization_id=self.organization.id,
            workflow_run_id=second_run.id,
            source_command_id=command.source_command_id,
            actor_subject=command.actor_subject,
            trace_id=command.trace_id,
        )
        with self.assertRaisesRegex(LegacyJobRequestConflict, "source_command_id"):
            repository.request(conflicting)

    def _command(self) -> RequestLegacyJobCommand:
        return RequestLegacyJobCommand(
            organization_id=self.organization.id,
            workflow_run_id=self.run.id,
            source_command_id=uuid.uuid4(),
            actor_subject="service|visionflow-control-plane",
            trace_id=uuid.uuid4().hex,
        )
