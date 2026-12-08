"""Offline reproduction of a restart between the batch commit and dispatch."""

import os
import sys
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

SERVICE_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = SERVICE_ROOT.parents[1]
sys.path[:0] = [str(SERVICE_ROOT), str(BACKEND_ROOT)]


class AutomationRestartHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_batch_launch_preserves_actor_and_commits_before_dispatch(self):
        with patch.dict(os.environ, {
            "DATABASE_URL": "postgresql+psycopg://fixture:fixture@127.0.0.1:1/fixture",
        }, clear=True):
            from app.routers import automation_batches
            from production.tenant_scope import current_scope

        batch = SimpleNamespace(
            id=uuid.uuid4(), organization_id=uuid.uuid4(),
            requested_by_subject="fixture-operator", settings={}, channel_profile_id=None,
        )
        job = SimpleNamespace(source_payload={}, attempt=0)
        session = MagicMock()
        run_id = "run_f123ab456000"

        def create(request):
            self.assertEqual(str(batch.organization_id), current_scope().organization_id)
            self.assertEqual(batch.requested_by_subject, current_scope().subject)
            return SimpleNamespace(id=run_id)

        async def start(saved_id):
            session.commit.assert_called_once()
            self.assertEqual(run_id, saved_id)
            self.assertEqual(run_id, job.production_run_id)
            self.assertEqual(batch.requested_by_subject, current_scope().subject)

        with (
            patch.object(automation_batches.InputNormalizer, "normalize"),
            patch.object(automation_batches.orchestrator, "create_run", side_effect=create),
            patch.object(automation_batches.orchestrator, "start_run", side_effect=start) as dispatch,
        ):
            await automation_batches._launch_job(session, batch, job)
            dispatch.assert_awaited_once()
        self.assertIsNone(current_scope())

    async def test_committed_legacy_batch_job_requires_reconciliation_after_restart(self):
        # The persisted row looks the same whether a provider already ran or
        # the API exited before dispatch. Leave the original run available.
        job = SimpleNamespace(
            id=uuid.uuid4(),
            batch_id=uuid.uuid4(),
            state="PROCESSING",
            production_run_id="run_f123ab456000",
            attempt=1,
            max_attempts=3,
        )
        batch = SimpleNamespace(
            id=job.batch_id,
            state="RUNNING",
            organization_id=uuid.uuid4(),
            requested_by_subject="fixture-operator",
        )

        with patch.dict(os.environ, {
            "DATABASE_URL": "postgresql+psycopg://fixture:fixture@127.0.0.1:1/fixture",
        }, clear=True):
            from app.routers import automation_batches

        session = MagicMock()
        durable_job = SimpleNamespace(batch_id=job.batch_id, production_run_id=str(uuid.uuid4()),
                                      state="PROCESSING", error_code=None)
        session.scalars.return_value = [job, durable_job]
        session.get.return_value = batch
        with (
            patch("app.infrastructure.database.get_engine", return_value=object()),
            patch("sqlalchemy.orm.Session") as session_factory,
            patch.object(automation_batches.orchestrator, "start_run", new_callable=AsyncMock) as start_run,
            patch.object(automation_batches.orchestrator, "request_resume", new_callable=AsyncMock) as resume,
            patch.object(automation_batches.orchestrator, "create_run") as create_run,
        ):
            session_factory.return_value.__enter__.return_value = session
            await automation_batches.resume_pending_automation_jobs()
            create_run.assert_not_called()
            start_run.assert_not_awaited()
            resume.assert_not_awaited()
        self.assertEqual("run_f123ab456000", job.production_run_id)
        self.assertEqual(1, job.attempt)
        self.assertEqual("PROCESSING", job.state)
        self.assertEqual("LEGACY_BATCH_RECOVERY_REQUIRED", job.error_code)
        self.assertIn("đối soát", job.error_message)
        self.assertIsNone(durable_job.error_code)
        session.commit.assert_called_once()
