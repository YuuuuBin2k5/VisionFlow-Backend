"""PostgreSQL transaction and replay checks for Production intake."""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
from pathlib import Path
import shutil
import subprocess
from threading import Barrier
import uuid

import pytest
import httpx
import requests
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from test_remote_render_repository import CONTROL_PLANE  # Adds the Control Plane to sys.path.
from test_production_tenant_boundary import ORG_A, ORG_B, boundary
from app.application.create_short_form import CreateShortFormCommand, IdempotencyKeyConflict
from app.infrastructure.models import (
    AutomationBatch, AutomationJob, ChannelProductionSchedule, MediaAsset, Organization, OutboxEvent, PublicationAttempt,
    PublishApproval, PublisherConnection, RenderJob,
    RenderWorker, VideoProject, WorkflowRun, WorkflowStep,
)
from app.infrastructure.production_workflow_repository import DISPATCH_STEP, SqlAlchemyProductionWorkflowRepository
from production.contracts import AutoVideoRequest, InputMode, ProductionRun, ProductionRunStatus, StageStatus
from production.execution_intent import execution_stages
from production.orchestrator import orchestrator
from production.remote_manifest import sha256_file
from production.remote_render import load_remote_run as read_remote_run
from production.tenant_scope import production_scope

_REQUEST = requests.sessions.Session.request


@pytest.fixture
def intake_database(monkeypatch):
    url = os.getenv("VISIONFLOW_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Select a disposable localhost PostgreSQL test URL explicitly")
    parsed = make_url(url)
    if (parsed.get_backend_name() != "postgresql" or parsed.host not in {"localhost", "127.0.0.1", "::1"}
            or set(parsed.query).difference({"sslmode"})):
        pytest.fail("Expected localhost PostgreSQL without routing overrides")
    monkeypatch.setenv("VISIONFLOW_VOICE_SYSTEM_ENABLED", "false")
    schema = "vf_intake_" + uuid.uuid4().hex
    raw = create_engine(url, connect_args={"connect_timeout": 5})
    with raw.begin() as db:
        db.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = raw.execution_options(schema_translate_map={None: schema})
    try:
        Organization.metadata.create_all(engine, tables=[
            model.__table__ for model in (
                Organization, VideoProject, WorkflowRun, WorkflowStep, OutboxEvent, RenderWorker, RenderJob,
                AutomationBatch, AutomationJob, ChannelProductionSchedule, MediaAsset, PublishApproval, PublisherConnection, PublicationAttempt,
            )
        ])
        org, other = uuid.uuid4(), uuid.uuid4()
        with Session(engine) as db:
            db.add_all([Organization(id=org, slug="test", name="Test"),
                        Organization(id=other, slug="other", name="Other")])
            db.commit()
        yield engine, org, other
    finally:
        with raw.begin() as db:
            db.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        raw.dispose()


def _intake(org):
    command = CreateShortFormCommand(org, "Fixture", "Offline brief", "intake:" + uuid.uuid4().hex)
    with production_scope(str(org), "fixture-operator"):
        run = orchestrator.build_run(AutoVideoRequest(request_id="fixture", instruction="Offline brief"), "temporary")
    return command, run


def test_legacy_commands_leave_production_work_to_its_dispatcher(intake_database):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from app.core.dubbing_claim import claim_next_dubbing_workflow
    from scripts.advance_stuck_workflow import advance_one
    from scripts.requeue_workflow import requeue_one
    from scripts.reset_stuck_rendering import reset_one

    engine, org, _ = intake_database
    command, run = _intake(org)
    command = replace(command, input_payload={"production_intake": True, "render_mode": "TRANSLATE_DUB"})
    with Session(engine) as db:
        workflow_id = SqlAlchemyProductionWorkflowRepository(db).accept(command, run)
        workflow = db.get(WorkflowRun, workflow_id)
        project = db.get(VideoProject, workflow.project_id)
        workflow.state = "QUEUED"
        db.commit()
        assert claim_next_dubbing_workflow(db, worker_id="fixture-worker") is None
        workflow.state = "RENDERING"
        db.commit()
        client = Mock()
        redis = Mock()
        assert not reset_one(workflow, project, db, client, redis, "fixture", False)
        assert db.get(WorkflowRun, workflow_id).state == "RENDERING"
        assert not requeue_one(workflow, project, redis, "fixture", False)
        assert not advance_one(workflow, project, client, False)
        assert not client.mock_calls and not redis.mock_calls
        assert db.scalar(select(WorkflowStep.id).where(WorkflowStep.workflow_run_id == workflow_id,
                                                       WorkflowStep.step_key == DISPATCH_STEP))


def test_legacy_batch_restart_holds_existing_id_and_projects_operator_reason(intake_database, monkeypatch):
    from app.infrastructure import database
    from app.routers import automation_batches

    engine, org, _ = intake_database
    monkeypatch.setattr(database, "get_engine", lambda: engine)
    monkeypatch.setattr(automation_batches.orchestrator, "start_run",
                        lambda *_: pytest.fail("Legacy run must not dispatch at startup"))
    run_id = "run_1e9ac0000001"
    with production_scope(str(org), "fixture-operator"):
        run = orchestrator.build_run(AutoVideoRequest(request_id="legacy", instruction="Legacy brief"), run_id)
    monkeypatch.setattr(automation_batches.run_repository, "get", lambda _: run)
    with Session(engine) as session:
        batch = AutomationBatch(organization_id=org, name="Legacy", state="RUNNING",
                                requested_by_subject="fixture-operator", idempotency_key="legacy-fixture")
        session.add(batch)
        session.flush()
        job = AutomationJob(batch_id=batch.id, position=0, title="Legacy", state="PROCESSING",
                            source_payload={}, production_run_id=run_id, attempt=1, max_attempts=1)
        session.add(job)
        session.commit()
        batch_id, job_id = batch.id, job.id

    asyncio.run(automation_batches.resume_pending_automation_jobs())
    asyncio.run(automation_batches.resume_pending_automation_jobs())
    with Session(engine) as session:
        batch = session.get(AutomationBatch, batch_id)
        [projection] = automation_batches._reconcile(session, batch)
        [job] = automation_batches._response(batch, [projection]).jobs
        assert job.id == job_id
        assert job.state == "PROCESSING"
        assert session.get(AutomationJob, job.id).attempt == 1
        assert job.production_run_id == run_id
        assert job.error_code == "LEGACY_BATCH_RECOVERY_REQUIRED"
        assert "đối soát" in job.error_message
        assert session.scalar(select(func.count(AutomationJob.id))) == 1
        assert session.scalar(select(func.count(WorkflowRun.id))) == 0


def test_concurrent_acceptance_and_restart_reuse_one_workflow(intake_database):
    engine, org, other = intake_database
    command, run = _intake(org)
    ready = Barrier(2)

    def accept():
        with Session(engine) as db:
            ready.wait(timeout=10)
            result = SqlAlchemyProductionWorkflowRepository(db).accept(command, run)
            db.commit()
            return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(accept) for _ in range(2)]
        workflow_id, replay_id = (call.result(timeout=20) for call in calls)
    assert workflow_id == replay_id

    with Session(engine) as db:
        for model in (WorkflowRun, VideoProject, WorkflowStep, OutboxEvent):
            assert db.scalar(select(func.count()).select_from(model)) == 1
        step = db.scalar(select(WorkflowStep))
        assert (step.workflow_run_id, step.step_key, step.state) == (workflow_id, DISPATCH_STEP, "pending")
        saved = ProductionRun.model_validate(step.input_payload["snapshot"])
        assert saved.id == str(workflow_id)
        assert saved.execution_intent.actor_id == "fixture-operator"
        assert all(stage.run_id == saved.id for stage in saved.stages)
        assert execution_stages(saved)
        repo = SqlAlchemyProductionWorkflowRepository(db)
        with pytest.raises(IdempotencyKeyConflict):
            repo.accept(replace(command, title="Different"), run)
        _, foreign_run = _intake(other)
        with pytest.raises(IdempotencyKeyConflict):
            repo.accept(replace(command, organization_id=other), foreign_run)


def test_outer_rollback_discards_workflow_and_dispatch(intake_database):
    engine, org, _ = intake_database
    command, run = _intake(org)
    with Session(engine) as db:
        SqlAlchemyProductionWorkflowRepository(db).accept(command, run)
        db.rollback()
    with Session(engine) as db:
        for model in (WorkflowRun, VideoProject, WorkflowStep, OutboxEvent):
            assert db.scalar(select(func.count()).select_from(model)) == 0


def test_dispatch_skips_remote_required_job_but_claims_other_work(intake_database):
    from app.application.production_intake import stage_production_run

    engine, org, _ = intake_database
    with Session(engine) as db, production_scope(str(org), "fixture-operator"):
        remote = stage_production_run(db, AutoVideoRequest(request_id="first", instruction="Remote fixture",
                                      overrides={"require_remote_render": True}), "first-remote-fixture-key")
        ordinary = stage_production_run(db, AutoVideoRequest(request_id="second", instruction="Ordinary fixture"),
                                        "second-ordinary-fixture-key")
        db.commit()
        repository = SqlAlchemyProductionWorkflowRepository(db)
        assert repository.claim(allow_remote_render=False).snapshot.id == ordinary.id
        db.commit()
        assert repository.claim(allow_remote_render=True).snapshot.id == remote.id


def test_console_intake_replays_and_projects_only_organization_runs(intake_database, boundary, monkeypatch):
    from app.application import production_intake
    engine, _, _ = intake_database
    monkeypatch.setattr(production_intake, "get_engine", lambda: engine)
    monkeypatch.setenv("VISIONFLOW_DURABLE_PRODUCTION", "1")
    with Session(engine) as db:
        db.add_all([
            Organization(id=uuid.UUID(ORG_A), slug="console-a", name="A"),
            Organization(id=uuid.UUID(ORG_B), slug="console-b", name="B"),
        ])
        db.commit()
    _, client, login = boundary
    login()
    headers = {"X-Organization-ID": ORG_A, "Idempotency-Key": uuid.uuid4().hex}
    payload = {"input_mode": "SCRIPT", "raw_script": "Nhìn bánh răng quay."}
    path = "/api/v1/production/runs"
    created = client.post(path, json=payload, headers=headers)
    assert created.status_code == 201, created.text
    run_id = created.json()["id"]
    assert client.post(path, json=payload, headers=headers).json()["id"] == run_id
    response = client.post(path, json={**payload, "raw_script": "Bản khác."}, headers=headers)
    assert response.status_code == 409, response.text
    assert client.get(path + "/" + run_id, headers=headers).json()["id"] == run_id
    assert [run["id"] for run in client.get(path, headers=headers).json()] == [run_id]
    login("editor-b")
    assert client.get(path + "/" + run_id, headers={"X-Organization-ID": ORG_B}).status_code == 404
    assert client.get(path, headers={"X-Organization-ID": ORG_B}).json() == []


def _expire_dispatch(db):
    step = db.scalar(select(WorkflowStep))
    step.output_payload = {**step.output_payload, "lease_until": "2000-01-01T00:00:00+00:00"}
    db.commit()


def test_daily_schedule_skips_dst_gap_and_uses_first_fold():
    from datetime import time
    from zoneinfo import ZoneInfo

    from app.application.channel_production_schedule import next_daily_slot

    zone = ZoneInfo("America/New_York")
    assert next_daily_slot(datetime(2026, 3, 8, 4, tzinfo=timezone.utc), zone, time(2, 30)) == datetime(
        2026, 3, 9, 6, 30, tzinfo=timezone.utc,
    )
    first_fold = datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)
    assert next_daily_slot(first_fold - timedelta(hours=1), zone, time(1, 30)) == first_fold
    assert next_daily_slot(first_fold, zone, time(1, 30)) == datetime(2026, 11, 2, 6, 30, tzinfo=timezone.utc)


def test_channel_schedule_versions_and_one_due_slot_run(
    intake_database, offline_production_runtime, monkeypatch,
):
    from datetime import time
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.application import channel_production_schedule
    from app.application.production_dispatch import execute_next_production_dispatch
    from app.core.oidc import VerifiedIdentity
    from app.domain.authorization import OrganizationRole
    from app.infrastructure.database import get_session
    from app.routers import auth, channel_production_schedules
    from production import artifact_storage, remote_render
    from production.channel_profile import ChannelProfile, channel_profile_registry
    from test_remote_render_integration import HttpObjectStorage

    engine, org, other = intake_database
    app = FastAPI()
    app.include_router(channel_production_schedules.router)
    app.dependency_overrides[auth.require_identity] = lambda: VerifiedIdentity(
        subject="scheduler-fixture", email=None, display_name=None,
    )

    def sessions():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_session] = sessions
    can_create = True

    def memberships(_):
        return SimpleNamespace(find_role=lambda subject, org_id: OrganizationRole.PRODUCER
                               if can_create and subject == "scheduler-fixture" and org_id == org else None)

    monkeypatch.setattr(channel_production_schedules, "SqlAlchemyOrganizationMembershipRepository", memberships)
    monkeypatch.setattr(channel_production_schedule, "SqlAlchemyOrganizationMembershipRepository", memberships)
    monkeypatch.setenv("VISIONFLOW_DURABLE_PRODUCTION", "1")
    monkeypatch.setenv("VISIONFLOW_RENDER_JOB_BACKEND", "postgres")
    monkeypatch.setattr(remote_render, "remote_render_enabled", lambda: True)
    monkeypatch.setenv("VISIONFLOW_CHANNEL_PROFILES_DIR", str(offline_production_runtime[2].exports_dir.parent / "profiles"))
    profile = ChannelProfile(id="cadence-fixture", channel_name="Fixture engineering", handle="fixture", language="en")
    with production_scope(str(org)):
        channel_profile_registry.register_profile(profile)
    storage = HttpObjectStorage()
    monkeypatch.setattr(artifact_storage, "get_artifact_storage", lambda: storage)
    monkeypatch.setattr(remote_render, "get_artifact_storage", lambda: storage)

    path = f"/organizations/{org}/channel-production-schedules/{profile.id}"
    body = {"expected_version": 0, "timezone": "UTC", "local_time": "13:00", "enabled": True,
            "editorial_direction": "Explain everyday mechanisms with an original concrete visual idea."}
    with TestClient(app) as api:
        assert api.get(path).json() is None
        assert api.put(path, json={**body, "timezone": "Invalid/Fixture"}).status_code == 422
        assert api.put(path.replace(str(org), str(other)), json=body).status_code == 403
        saved = api.put(path, json=body)
        assert saved.status_code == 200, saved.text
        assert saved.json()["version"] == 1
        assert api.put(path, json=body).status_code == 409
        with Session(engine) as db:
            connection = PublisherConnection(
                organization_id=org, provider="youtube", provider_account_id="schedule-channel",
                display_name="Fixture", encrypted_refresh_token="fixture", connected_by_subject="scheduler-fixture",
            )
            db.add(connection)
            db.commit()
            connection_id = str(connection.id)
        grant = {"expected_version": 0, "enabled": True, "publisher_connection_id": connection_id,
                 "expires_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()}
        policy_path = path + "/publication-policy"
        assert api.put(policy_path, json={**grant, "publisher_connection_id": str(uuid.uuid4())}).status_code == 422
        granted = api.put(policy_path, json=grant)
        assert granted.status_code == 200, granted.text
        assert api.put(policy_path, json=grant).status_code == 409

        with Session(engine) as db:
            schedule = db.get(ChannelProductionSchedule, (org, profile.id))
            due = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=1)
            schedule.local_time = due.strftime("%H:%M")
            schedule.next_run_at = due
            db.commit()

        with production_scope(str(org)):
            channel_profile_registry.register_profile(profile.model_copy(update={"channel_name": "Later edit"}))

        start = Barrier(2, timeout=10)

        def dispatch(_):
            start.wait()
            with Session(engine) as db:
                return channel_production_schedule.dispatch_due_channel_schedule(db)

        with ThreadPoolExecutor(max_workers=2) as workers:
            assert sorted(workers.map(dispatch, range(2))) == [False, True]

        assert asyncio.run(execute_next_production_dispatch(lambda: Session(engine)))
        with Session(engine) as db:
            schedule = db.get(ChannelProductionSchedule, (org, profile.id))
            run = SqlAlchemyProductionWorkflowRepository(db).get_snapshot(org, schedule.last_workflow_id)
            research = next(stage for stage in run.stages if stage.stage_name == "research_story")
            assert run.execution_intent.actor_id == "scheduler-fixture"
            workflow = db.get(WorkflowRun, schedule.last_workflow_id)
            assert workflow.input_payload["publication_delegate"]["channel_id"] == "schedule-channel"
            assert run.request.overrides["channel_profile_snapshot"]["channel_name"] == profile.channel_name
            assert research.output_json["idea_selection"]["selected_angle"] == run.story_plan.angle
            assert research.output_json["idea_selection"]["external_verification_performed"] is False
            repository = SqlAlchemyProductionWorkflowRepository(db)
            assert repository.recent_scheduled_angles(org, profile.id) == [run.story_plan.angle]
            assert repository.recent_scheduled_angles(uuid.UUID(ORG_B), profile.id) == []
            assert repository.recent_scheduled_angles(org, "another-profile") == []
            assert run.status == ProductionRunStatus.WAITING_FOR_RENDER_WORKER, run.error_message
            assert db.scalars(select(RenderJob)).one().run_id == run.id
            assert db.scalar(select(func.count()).select_from(PublicationAttempt)) == 0
            assert schedule.next_run_at == channel_production_schedule.next_daily_slot(
                due, ZoneInfo("UTC"), time.fromisoformat(schedule.local_time),
            )
            schedule.last_slot_date = None
            expired = due - timedelta(hours=3)
            schedule.local_time = expired.strftime("%H:%M")
            schedule.next_run_at = expired
            db.commit()
            assert channel_production_schedule.dispatch_due_channel_schedule(db)
            assert schedule.attention_code == "SLOT_EXPIRED"
            assert schedule.next_run_at > due
            schedule.last_slot_date = None
            schedule.local_time = due.strftime("%H:%M")
            schedule.next_run_at = due - timedelta(days=2)
            can_create = False
            db.commit()
            assert channel_production_schedule.dispatch_due_channel_schedule(db)
            assert schedule.attention_code == "CREATE_PERMISSION_REQUIRED"
            assert schedule.next_run_at is None
            assert db.scalar(select(func.count()).select_from(WorkflowRun)) == 1


def test_channel_schedule_catches_up_only_the_current_slot_after_downtime(intake_database, monkeypatch):
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo

    from app.application import channel_production_schedule as scheduler
    from app.domain.authorization import OrganizationRole
    from production.channel_profile import ChannelProfile

    engine, org, _ = intake_database
    zone = ZoneInfo("Asia/Bangkok")
    monkeypatch.setattr(scheduler, "SqlAlchemyOrganizationMembershipRepository", lambda _: SimpleNamespace(
        find_role=lambda subject, tenant: (
            OrganizationRole.ADMINISTRATOR if subject == "fixture-operator" and tenant == org else None
        ),
    ))
    profile = ChannelProfile(id="catch-up-fixture", channel_name="Fixture", handle="fixture")
    with Session(engine) as db:
        now = db.scalar(select(func.clock_timestamp()))
        slot = (now - timedelta(minutes=15)).astimezone(zone).replace(second=0, microsecond=0)
        schedule = ChannelProductionSchedule(
            organization_id=org, profile_id=profile.id, version=1,
            timezone=zone.key, local_time=slot.strftime("%H:%M"),
            next_run_at=slot - timedelta(days=4), updated_by="fixture-operator",
            editorial_direction="Produce one original short video after recovery.",
            profile_snapshot=profile.model_dump(mode="json"),
        )
        db.add(schedule)
        db.commit()
        assert scheduler.dispatch_due_channel_schedule(db)
        assert not scheduler.dispatch_due_channel_schedule(db)
        assert schedule.last_slot_date == slot.date().isoformat()
        assert schedule.next_run_at == slot + timedelta(days=1)
        [workflow] = db.scalars(select(WorkflowRun)).all()
        assert workflow.id == schedule.last_workflow_id
        snapshot = SqlAlchemyProductionWorkflowRepository(db).get_snapshot(org, workflow.id)
        assert snapshot.request.overrides["editorial_schedule"]["scheduled_at"] == slot.astimezone(timezone.utc).isoformat()
        assert snapshot.request.overrides["require_remote_render"] is True
        assert db.scalar(select(func.count(RenderJob.id))) == 0
        assert db.scalar(select(func.count(PublicationAttempt.id))) == 0
        previous_workflow_id = schedule.last_workflow_id
        schedule.last_slot_date = (slot.date() - timedelta(days=1)).isoformat()
        schedule.next_run_at = slot
        db.commit()
        assert scheduler.dispatch_due_channel_schedule(db)
        assert schedule.last_workflow_id == previous_workflow_id
        assert schedule.last_slot_date == (slot.date() - timedelta(days=1)).isoformat()
        assert schedule.attention_code == "PRIOR_PRODUCTION_IN_PROGRESS"
        assert schedule.next_run_at > slot
        assert db.scalar(select(func.count()).select_from(WorkflowRun)) == 1
        dispatch_step = db.scalar(select(WorkflowStep).where(
            WorkflowStep.workflow_run_id == previous_workflow_id,
            WorkflowStep.step_key == DISPATCH_STEP,
        ))
        dispatch_step.state = "completed"
        render_job = RenderJob(
            run_id=str(previous_workflow_id), status="WAITING_FOR_WORKER",
            render_spec_version="fixture-v1", render_spec_json={}, render_input_hash="0" * 64,
            idempotency_key="catch-up-render-fixture",
        )
        db.add(render_job)
        schedule.next_run_at = slot
        schedule.attention_code = None
        db.commit()
        assert scheduler.dispatch_due_channel_schedule(db)
        assert schedule.last_workflow_id == previous_workflow_id
        assert schedule.attention_code == "PRIOR_PRODUCTION_IN_PROGRESS"
        assert db.scalar(select(func.count()).select_from(WorkflowRun)) == 1

        render_job.status = "FAILED"
        dispatch_step.state = "reconciliation_required"
        schedule.next_run_at = slot
        db.commit()
        assert scheduler.dispatch_due_channel_schedule(db)
        assert schedule.last_workflow_id == previous_workflow_id
        assert schedule.attention_code == "PRIOR_PRODUCTION_REQUIRES_RECONCILIATION"
        assert db.scalar(select(func.count()).select_from(WorkflowRun)) == 1


def test_local_production_render_refuses_backend_ffmpeg(monkeypatch):
    from types import SimpleNamespace

    from production import remote_render
    from production.pipeline_stages import execute_stage

    monkeypatch.setattr(remote_render, "remote_render_enabled", lambda: False)
    run = SimpleNamespace(request=SimpleNamespace(
        target_duration_sec=55, channel_profile_id=None, overrides={"require_remote_render": True},
    ))
    with pytest.raises(RuntimeError, match="REMOTE_RENDER_CONFIGURATION_REQUIRED"):
        asyncio.run(execute_stage(run, "render_handoff", None))


def test_remote_narration_slot_does_not_wait_and_releases_on_rollback(intake_database):
    from production.remote_render import try_acquire_remote_narration_slot

    engine, _, _ = intake_database
    with Session(engine) as first, Session(engine) as second:
        assert first.scalar(select(func.pg_backend_pid())) != second.scalar(select(func.pg_backend_pid()))
        assert try_acquire_remote_narration_slot(first)
        assert not try_acquire_remote_narration_slot(second)
        first.rollback()
        assert try_acquire_remote_narration_slot(second)


def test_render_rights_follows_uploaded_visual_and_narration_bytes(tmp_path):
    from dataclasses import replace
    from production.canonical_renderer import CanonicalRenderSpec
    from production.contracts import ProductionStageRun
    from production.license_gate import LicenseDecision
    from production.remote_render import build_portable_manifest
    from production.render_rights import evaluated_render_inputs
    from production.stock_pipeline import NormalizedAssetCandidate, to_legacy_candidate
    from test_remote_render_integration import HttpObjectStorage

    clip = tmp_path / "video.mp4"
    clip.write_bytes(b"video fixture bytes")
    audio = tmp_path / "voice.wav"
    audio.write_bytes(b"voice fixture bytes")
    source = NormalizedAssetCandidate(
        provider="pexels", provider_asset_id="fixture", source_url="https://fixture.invalid/asset",
        preview_url="", download_url="https://fixture.invalid/media", creator="Fixture Artist",
        width=1, height=1, duration_sec=3,
        license_id="Pexels License", license_url="https://fixture.invalid/license", attribution_text="Fixture Artist",
        commercial_use_allowed=True, derivatives_allowed=True, attribution_required=False, share_alike=False,
        license_decision=LicenseDecision.ALLOW, materialized_sha256=sha256_file(clip), local_path=str(clip),
    )
    candidate = to_legacy_candidate(source, materialized_url="https://fixture.invalid/object")
    receipt = candidate.provenance["rights_receipt"]
    assert "rights_receipt" not in to_legacy_candidate(replace(source, third_party_warning=True),
                                                        materialized_url=candidate.media_url).provenance
    run_id = "rights-fixture"
    run = orchestrator.build_run(AutoVideoRequest(request_id=run_id, instruction="Fixture"), run_id)
    run.stages = [ProductionStageRun(id="tts-fixture", run_id=run_id, stage_name="tts_timing",
                                     status=StageStatus.COMPLETED,
                                     output_json={"items": [{"checksum_sha256": sha256_file(audio)}]})]
    spec = CanonicalRenderSpec(
        run_id=run_id, output_path=tmp_path / "final.mp4", duration_seconds=3,
        video_sources=[{"file_path": str(clip), "duration": 3, "rights_receipt": receipt}],
        audio_sources=[str(audio)],
    )
    receipts = {}
    manifest = build_portable_manifest(spec, uuid.uuid4(), HttpObjectStorage(), visual_receipts=receipts)
    assert "rights_receipt" not in json.dumps(manifest.persisted())
    result = evaluated_render_inputs(run, manifest, receipts)
    assert result["visuals"][0]["checksum_sha256"] == sha256_file(clip)
    assert result["narration_checksums"] == [sha256_file(audio)]
    audio.write_bytes(b"replaced narration")
    wrong_voice = build_portable_manifest(spec, uuid.uuid4(), HttpObjectStorage(), visual_receipts={})
    assert evaluated_render_inputs(run, wrong_voice, receipts) is None
    clip.write_bytes(b"replaced visual")
    receipts = {}
    wrong_visual = build_portable_manifest(spec, uuid.uuid4(), HttpObjectStorage(), visual_receipts=receipts)
    assert not receipts and evaluated_render_inputs(run, wrong_visual, receipts) is None


def test_stock_storage_namespaced_for_backend_only(tmp_path):
    from types import SimpleNamespace
    from production.artifact_storage import ArtifactStorage
    from production.remote_manifest import validate_storage_ref

    written = []
    adapter = SimpleNamespace(put_file=lambda key, path, **kwargs: written.append(key),
                              generate_presigned_download_url=lambda key, **kwargs: key)
    storage = ArtifactStorage(adapter)
    key = "visionflow/production/stock/workflow/scene/encoded.mp4"
    path = tmp_path / "encoded.mp4"
    path.write_bytes(b"fixture bytes")
    storage.put_file(key, path, "video/mp4")
    assert written == [key]
    assert storage.presigned_download(key) == key
    with pytest.raises(ValueError):
        storage.presigned_download("visionflow/production/stock/../secret.mp4")
    with pytest.raises(ValueError):
        validate_storage_ref(key)


@pytest.mark.parametrize("outcome", ["incomplete", "missing_rights", "revoked", "accepted", "expired"])
def test_delegation_binds_export_and_rechecks_before_transfer(intake_database, monkeypatch, outcome):
    from types import SimpleNamespace

    from cryptography.fernet import Fernet
    from fastapi import HTTPException
    from app.application import delegated_publication, production_intake
    from app.application.channel_production_schedule import dispatch_due_channel_schedule
    from app.application import channel_production_schedule
    from app.domain.authorization import OrganizationRole
    from app.infrastructure.production_export_repository import record_verified_production_export
    from app.routers import integrations
    from production.channel_profile import ChannelProfile
    from production.contracts import (
        AssetCandidate, AssetResolutionResult, EditorPlan, QualityAxisReport, QualityReport,
        QualityStatus, RenderArtifact, SceneAssetResolution, ScriptPlan,
    )
    from production.review_policy import REQUIRED_AXES

    engine, org, _ = intake_database
    memberships = lambda _: SimpleNamespace(find_role=lambda subject, tenant: (
        OrganizationRole.ADMINISTRATOR if subject == "fixture-operator" and tenant == org else None
    ))
    monkeypatch.setattr(delegated_publication, "SqlAlchemyOrganizationMembershipRepository", memberships)
    monkeypatch.setattr(channel_production_schedule, "SqlAlchemyOrganizationMembershipRepository", memberships)
    monkeypatch.setattr(integrations, "_require_publisher_identity", lambda _: None)
    monkeypatch.setenv("VISIONFLOW_PUBLISHER_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    now = datetime.now(timezone.utc)
    due = now.replace(second=0, microsecond=0) - timedelta(minutes=1)
    with Session(engine) as db:
        connection = PublisherConnection(
            organization_id=org, provider="youtube", provider_account_id="fixture-channel",
            display_name="Fixture", encrypted_refresh_token="fixture", connected_by_subject="fixture-operator",
        )
        db.add(connection)
        db.flush()
        policy = {"version": 1, "enabled": True, "visibility": "unlisted", "connection_id": str(connection.id),
                  "channel_id": connection.provider_account_id, "granted_by": "fixture-operator",
                  "expires_at": (now + timedelta(hours=1)).isoformat()}
        profile = ChannelProfile(id="delegate-fixture", channel_name="Fixture", handle="fixture")
        schedule = ChannelProductionSchedule(
            organization_id=org, profile_id=profile.id, version=1, timezone="UTC",
            local_time=due.strftime("%H:%M"), next_run_at=due, updated_by="fixture-operator",
            editorial_direction="Original educational fixture", profile_snapshot=profile.model_dump(mode="json"),
            publication_policy=policy,
        )
        db.add(schedule)
        db.commit()
        assert dispatch_due_channel_schedule(db)
        workflow = db.get(WorkflowRun, schedule.last_workflow_id)
        run = SqlAlchemyProductionWorkflowRepository(db).get_snapshot(org, workflow.id)
        run.status = ProductionRunStatus.HUMAN_REVIEW_PENDING
        run.render_artifact = RenderArtifact(
            run_id=run.id, output_path_ref="/fixture", storage_ref="fixture/export.mp4",
            checksum_sha256="a" * 64, duration_seconds=5, file_size_bytes=400,
        )
        run.script_plan = ScriptPlan(title="Approved fixture metadata")
        run.editor_plan = EditorPlan(plan_id="fixture")
        run.resolved_assets = AssetResolutionResult(run_id=run.id, resolutions=[
            SceneAssetResolution(scene_id="scene", intent_id="shot", selected_candidate=AssetCandidate(
                asset_id="fixture", source_id="source", provider="fixture",
            )),
        ])
        run.quality_report = QualityReport(
            run_id=run.id, report_id="fixture-qc", stage_name="final_qc", overall_status=QualityStatus.PASS,
            evaluated_axes=list(REQUIRED_AXES),
            axes={name: QualityAxisReport(status=QualityStatus.PASS, evidence=[f"{name}: synthetic acceptance fixture"])
                  for name in REQUIRED_AXES},
        )
        if outcome == "incomplete":
            run.quality_report.axes["story"].status = QualityStatus.NOT_EVALUATED
        input_rights = {"visuals": [{
            "artifact_id": "fixture", "checksum_sha256": "b" * 64, "provider": "fixture", "provider_asset_id": "asset",
            "source_url": "https://fixture.invalid/source", "license_url": "https://fixture.invalid/license",
            "license_id": "Fixture License", "attribution": "Fixture attribution",
        }], "narration_checksums": ["c" * 64]}
        record_verified_production_export(db, run, uuid.uuid4(),
                                          input_rights=input_rights if outcome != "missing_rights" else None)
        db.commit()
        assert db.scalar(select(func.count()).select_from(PublishApproval)) == 0
        assert run.human_review is None
        if outcome in {"incomplete", "missing_rights"}:
            assert workflow.state == "DRAFT"
            assert db.scalar(select(func.count()).select_from(PublicationAttempt)) == 0
            return
        assert workflow.state == "PUBLISHING"
        attempt = db.scalars(select(PublicationAttempt)).one()
        receipt = db.scalars(select(WorkflowStep).where(
            WorkflowStep.step_key == delegated_publication.DELEGATED_APPROVAL_STEP,
        )).one()
        assert receipt.output_payload["artifact_sha256"] == "a" * 64
        assert receipt.output_payload["review_revision"] == run.review_revision
        assert receipt.output_payload["metadata"]["title"] == run.script_plan.title
        assert "Fixture attribution" in receipt.output_payload["metadata"]["description"]
        assert db.scalar(select(func.count()).select_from(OutboxEvent).where(
            OutboxEvent.aggregate_id == attempt.id,
        )) == 1
        monkeypatch.setattr(production_intake, "get_engine", lambda: engine)
        if outcome == "accepted":
            with production_scope(str(org)):
                assert production_intake.project_youtube_publication(run).youtube_publication == {
                    "status": "PUBLISHING", "reason": "WAITING_FOR_PUBLISHER", "channel_name": "Fixture",
                }
        attempt.state = "claimed"
        attempt.lease_token = "fixture-lease"
        attempt.lease_expires_at = now + timedelta(minutes=2)
        if outcome == "revoked":
            schedule.publication_policy = {**policy, "version": 2, "enabled": False}
        db.commit()
        if outcome == "accepted":
            with production_scope(str(org)):
                assert production_intake.project_youtube_publication(run).youtube_publication["reason"] == "PUBLISHER_PREPARING"
            active_lease = attempt.lease_expires_at
            attempt.lease_expires_at = now - timedelta(seconds=1)
            db.commit()
            with production_scope(str(org)):
                assert production_intake.project_youtube_publication(run).youtube_publication["reason"] == "WAITING_FOR_PUBLISHER_RECOVERY"
            attempt.lease_expires_at = active_lease
            db.commit()
        request = integrations.SaveYouTubeUploadSessionRequest(
            organization_id=org, publisher_connection_id=connection.id, lease_token="fixture-lease",
            session_url="https://www.googleapis.com/upload/youtube/v3/videos?upload_id=fixture-delegate",
        )
        if outcome == "revoked":
            with pytest.raises(HTTPException) as error:
                integrations.save_youtube_upload_session(attempt.id, request, identity=None, session=db)
            assert error.value.status_code == 409
            assert (attempt.state, workflow.state, receipt.state) == ("failed", "DRAFT", "revoked")
        else:
            integrations.save_youtube_upload_session(attempt.id, request, identity=None, session=db)
            if outcome == "accepted":
                with production_scope(str(org)):
                    assert production_intake.project_youtube_publication(run).youtube_publication["reason"] == "UPLOAD_IN_PROGRESS"
            assert attempt.state == "uploading"
            if outcome == "expired":
                from unittest.mock import Mock

                attempt.lease_expires_at = now - timedelta(seconds=1)
                db.commit()
                monkeypatch.setattr(integrations, "_production_connection_token",
                                    lambda *_: ("fixture-channel", "fixture-token"))
                probe = Mock(return_value=SimpleNamespace(status_code=404))
                monkeypatch.setattr(integrations.requests, "put", probe)
                assert integrations.reconcile_one_production_publication(db)
                assert not integrations.reconcile_one_production_publication(db)
                probe.assert_called_once()
                assert probe.call_args.kwargs["data"] == b""
                assert attempt.state == "uploading" and workflow.state == "PUBLISHING"
                assert attempt.failure_code == "UPLOAD_SESSION_EXPIRED"
                assert attempt.external_video_id is None and attempt.lease_token is None
                saved = db.scalar(select(WorkflowStep).where(
                    WorkflowStep.step_key == f"youtube_upload_session:{attempt.id}",
                ))
                assert saved.state == "expired" and saved.output_payload["encrypted_url"]
                with pytest.raises(HTTPException) as claim:
                    integrations.claim_youtube_publication_attempt(
                        attempt.id, integrations.ClaimPublicationAttemptRequest(organization_id=org, supports_resume=True),
                        identity=None, session=db,
                    )
                assert claim.value.detail == {"code": "PUBLICATION_ATTEMPT_RECONCILING"}
                integrations.fail_youtube_publication_attempt_terminal(
                    attempt.id, integrations.FailPublicationAttemptTerminalRequest(
                        organization_id=org, failure_code="UPLOAD_OUTCOME_UNKNOWN",
                    ), identity=None, session=db,
                )
                assert attempt.failure_code == "UPLOAD_SESSION_EXPIRED"
                assert db.scalar(select(func.count()).select_from(PublicationAttempt)) == 1
                with production_scope(str(org)):
                    assert production_intake.project_youtube_publication(run).youtube_publication == {
                        "status": "RECONCILIATION_REQUIRED", "channel_name": "Fixture",
                        "reason": "UPLOAD_SESSION_EXPIRED", "attempt_id": str(attempt.id),
                    }
                monkeypatch.setattr(integrations, "SqlAlchemyOrganizationMembershipRepository", memberships)
                identity = SimpleNamespace(subject="fixture-operator", email=None)
                command = integrations.ConfirmExpiredPublicationRequest(
                    organization_id=org, video_id="fixtureABCD",
                    evidence_note="Compared the title, upload time and playback with the approved export.",
                )
                confirm = integrations.confirm_expired_youtube_publication
                view = {"id": command.video_id, "snippet": {"channelId": "other-channel"},
                        "processingDetails": {"processingStatus": "succeeded"},
                        "status": {"privacyStatus": "unlisted"}}
                mock_verify = Mock(return_value=SimpleNamespace(status_code=200, json=lambda: {"items": [view]}))
                monkeypatch.setattr(integrations.requests, "get", mock_verify)
                with pytest.raises(HTTPException) as denied:
                    confirm(attempt.id, command, SimpleNamespace(subject="other", email=None), db)
                assert denied.value.status_code == 403
                with pytest.raises(HTTPException) as wrong_channel:
                    confirm(attempt.id, command, identity, db)
                assert wrong_channel.value.status_code == 409
                assert attempt.state == "uploading" and attempt.external_video_id is None
                view["snippet"]["channelId"] = "fixture-channel"
                confirmed = confirm(attempt.id, command, identity, db)
                assert confirmed["state"] == "succeeded"
                assert confirm(attempt.id, command, identity, db) == confirmed
                assert mock_verify.call_count == 2
                assert workflow.state == "PUBLISHED"
                published = db.scalar(select(WorkflowStep).where(WorkflowStep.step_key == "publish"))
                assert published.output_payload["reconciliation"]["actor"] == identity.subject
                assert published.output_payload["reconciliation"]["artifact_sha256"] == "a" * 64
                return
            schedule.publication_policy = {**policy, "version": 2, "enabled": False}
            attempt.lease_expires_at = now - timedelta(seconds=1)
            db.commit()
            with pytest.raises(HTTPException) as error:
                integrations.claim_youtube_publication_attempt(
                    attempt.id, integrations.ClaimPublicationAttemptRequest(organization_id=org, supports_resume=True),
                    identity=None, session=db,
                )
            assert error.value.detail == {"code": "PUBLICATION_ATTEMPT_RECONCILING"}
            assert attempt.state == "uploading" and workflow.state == "PUBLISHING"


@pytest.mark.parametrize("publish", [False, True, "scheduled", "redis", "editorial", "editorial_ack_lost", "backup_restore"])
def test_committed_batch_dispatch_survives_api_restart_and_renders_over_http(
    intake_database, offline_production_runtime, monkeypatch, tmp_path, publish,
):
    from app.application import production_intake
    from app.application import production_publication
    from app.application.production_dispatch import execute_next_production_dispatch
    from app.infrastructure import database
    from app import production_access
    from app.core.oidc import VerifiedIdentity
    from app.domain.authorization import OrganizationRole
    from app.routers import automation_batches, render_workers, auth
    from production import artifact_storage, remote_render
    from production.canonical_renderer import CanonicalFFmpegRenderer
    from production.remote_worker_auth import worker_scope_middleware
    from test_remote_render_integration import HttpObjectStorage, TOKEN_A, serve
    from worker.remote_render_worker import RemoteRenderWorker, WorkerConfig
    from fastapi import Depends, FastAPI
    from types import SimpleNamespace
    from production.production_controller import router

    engine, _, _ = intake_database
    org = uuid.UUID(ORG_A)
    lose_final_response = publish == "editorial_ack_lost"
    if lose_final_response:
        publish = "editorial"
    if publish in {"redis", "editorial"}:
        from production.stock_pipeline import NormalizedAssetCandidate, to_legacy_candidate
        from production.license_gate import LicenseDecision

        fixture_resolver = offline_production_runtime[3]
        resolve = fixture_resolver.side_effect

        async def resolve_with_rights(*args, **kwargs):
            result = await resolve(*args, **kwargs)
            for resolution in result.resolutions:
                selected = resolution.selected_candidate
                source = NormalizedAssetCandidate(
                    provider="pexels", provider_asset_id="render-fixture",
                    source_url="https://fixture.invalid/source", preview_url="",
                    download_url="https://fixture.invalid/media", creator="Fixture",
                    width=160, height=90, duration_sec=selected.duration_sec,
                    license_id="Pexels License", license_url="https://fixture.invalid/license",
                    attribution_text="Fixture footage", commercial_use_allowed=True, derivatives_allowed=True,
                    attribution_required=False, share_alike=False, license_decision=LicenseDecision.ALLOW,
                    materialized_sha256=sha256_file(Path(selected.media_url)), local_path=selected.media_url,
                )
                receipt = to_legacy_candidate(source, materialized_url="https://fixture.invalid/materialized")
                selected.provenance["rights_receipt"] = receipt.provenance["rights_receipt"]
            return result

        fixture_resolver.side_effect = resolve_with_rights
    app = FastAPI()
    app.include_router(router, prefix="/api/v1", dependencies=[Depends(production_access.require_production_access)])
    app.include_router(automation_batches.router, prefix="/api/v1")
    app.dependency_overrides[auth.require_identity] = lambda: VerifiedIdentity(
        subject="fixture-operator", email=None, display_name=None,
    )
    monkeypatch.setattr(production_access, "SqlAlchemyOrganizationMembershipRepository", lambda _: SimpleNamespace(
        find_role=lambda subject, organization_id: (
            OrganizationRole.ADMINISTRATOR if subject == "fixture-operator" and organization_id == org else None
        ),
    ))
    publish_permission = {"enabled": True}
    monkeypatch.setattr(automation_batches, "SqlAlchemyOrganizationMembershipRepository", lambda _: SimpleNamespace(
        find_role=lambda subject, organization_id: (
            OrganizationRole.ADMINISTRATOR if publish_permission["enabled"] and subject == "fixture-operator"
            and organization_id == org else None
        ),
    ))
    storage = HttpObjectStorage()
    storage.mount(app)
    app.include_router(render_workers.router, prefix="/api/v1")
    app.middleware("http")(worker_scope_middleware)

    def sessions():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[database.get_session] = sessions
    app.dependency_overrides[artifact_storage.get_artifact_storage] = lambda: storage
    monkeypatch.setenv("VISIONFLOW_DURABLE_PRODUCTION", "1")
    monkeypatch.setenv("VISIONFLOW_RENDER_JOB_BACKEND", "postgres")
    monkeypatch.setenv("VISIONFLOW_WORKER_TOKENS", json.dumps({"desktop-a": TOKEN_A}))
    monkeypatch.setattr(database, "get_engine", lambda: engine)
    monkeypatch.setattr(production_intake, "get_engine", lambda: engine)
    monkeypatch.setattr(production_publication, "get_engine", lambda: engine)
    monkeypatch.setattr(remote_render, "remote_render_enabled", lambda: True)
    monkeypatch.setattr(remote_render, "load_remote_run", read_remote_run)
    monkeypatch.setattr(remote_render, "get_artifact_storage", lambda: storage)
    monkeypatch.setattr(artifact_storage, "get_artifact_storage", lambda: storage)
    # The in-process worker's object transport uses requests. Only this test
    # permits loopback HTTP on the dynamically bound fixture origin.
    from urllib.parse import urlsplit
    transport = requests.sessions.Session.send
    expected_origin = None
    if publish in {"redis", "editorial"} and not os.getenv("VISIONFLOW_TEST_REDIS_URL"):
        pytest.skip("Select a dedicated localhost Redis test server")

    def loopback_only(session, request, **kwargs):
        url = urlsplit(request.url)
        assert f"{url.scheme}://{url.netloc}" == expected_origin
        return transport(session, request, **kwargs)

    with Session(engine) as db:
        db.add(Organization(id=org, slug="operator-fixture", name="Operator fixture"))
        db.flush()
        connection_ids = [uuid.uuid4(), uuid.uuid4()]
        db.add_all([PublisherConnection(
            id=key, organization_id=org, provider="youtube", provider_account_id=f"fixture-{index}",
            display_name="Fixture channel", encrypted_refresh_token="fixture-only", connected_by_subject="fixture-operator",
        ) for index, key in enumerate(connection_ids)])
        db.commit()

    batch_path = f"/api/v1/organizations/{org}/automation-batches"
    request_body = {
        "name": "Restart fixture", "execution_mode": "LOCAL_PRODUCTION", "approval_policy": "REVIEW_REQUIRED",
        "items": [{"payload": {
            "title": "Offline fixture",
            "scenes": [{"narration": "Nhìn bánh răng quay."}, {"narration": "Quan sát trục dẫn."},
                       {"narration": "Vòng quay hoàn tất."}],
        }}],
    }
    if publish in {"scheduled", "redis"}:
        request_body.update(
            auto_schedule=True, schedule_platform="YOUTUBE",
            schedule_start_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
            youtube_publisher_connection_id=str(connection_ids[0]),
        )
    if publish == "editorial":
        from app.application import channel_production_schedule, delegated_publication
        from production.channel_profile import ChannelProfile
        from production.quality_orchestrator import quality_orchestrator
        from production.contracts import QualityAxisReport, QualityStatus

        def memberships(_):
            return SimpleNamespace(find_role=lambda subject, organization_id: OrganizationRole.ADMINISTRATOR
                                   if subject == "fixture-operator" and organization_id == org else None)

        monkeypatch.setattr(channel_production_schedule, "SqlAlchemyOrganizationMembershipRepository", memberships)
        monkeypatch.setattr(delegated_publication, "SqlAlchemyOrganizationMembershipRepository", memberships)
        # The non-editorial axes are independent of the new operator assessment;
        # the fixture supplies their acceptance while real FFmpeg creates and samples the video.
        def passed(*args):
            return QualityAxisReport(status=QualityStatus.PASS, evidence=["Fixture acceptance"])

        monkeypatch.setattr(quality_orchestrator.technical_evaluator, "evaluate", passed)
        monkeypatch.setattr(quality_orchestrator.editorial_evaluator, "evaluate", passed)
        monkeypatch.setattr(quality_orchestrator.semantic_evaluator, "evaluate", lambda **_: (
            QualityAxisReport(status=QualityStatus.NOT_EVALUATED),
            QualityAxisReport(status=QualityStatus.NOT_EVALUATED, warnings=["CONTENT_REVIEW_REQUIRED: fixture"]),
        ))
        with Session(engine) as db:
            now = datetime.now(timezone.utc)
            due = now.replace(second=0, microsecond=0) - timedelta(minutes=1)
            profile = ChannelProfile(id="editorial-fixture", channel_name="Fixture", handle="fixture", language="en")
            schedule = ChannelProductionSchedule(
                organization_id=org, profile_id=profile.id, version=1, timezone="UTC",
                local_time=due.strftime("%H:%M"), next_run_at=due, updated_by="fixture-operator",
                editorial_direction="Explain an everyday mechanism", profile_snapshot=profile.model_dump(mode="json"),
                publication_policy={"version": 1, "enabled": True, "visibility": "unlisted",
                                    "connection_id": str(connection_ids[0]), "channel_id": "fixture-0",
                                    "granted_by": "fixture-operator", "expires_at": (now + timedelta(hours=1)).isoformat()},
            )
            db.add(schedule)
            db.commit()
            assert channel_production_schedule.dispatch_due_channel_schedule(db)
            run_id = str(schedule.last_workflow_id)
    else:
        run_id, batch_id = _create_fixture_batch(app, batch_path, request_body, publish, monkeypatch)

    with Session(engine) as db:
        assert uuid.UUID(run_id)
        assert db.scalar(select(func.count()).select_from(WorkflowRun)) == 1
        assert db.scalar(select(WorkflowStep.state)) == "pending"
        assert db.scalar(select(func.count()).select_from(RenderJob)) == 0

    if publish == "scheduled":
        from app.application.production_intake import get_production_snapshot

        with monkeypatch.context() as disabled:
            disabled.setattr(remote_render, "remote_render_enabled", lambda: False)
            assert not asyncio.run(execute_next_production_dispatch(lambda: Session(engine)))
            with production_scope(str(org), "fixture-operator"):
                waiting = get_production_snapshot(run_id)
                assert waiting.dispatch_wait_reason == "REMOTE_RENDER_CONFIGURATION_REQUIRED"
        with monkeypatch.context() as wrong_queue:
            wrong_queue.setenv("VISIONFLOW_RENDER_JOB_BACKEND", "memory")
            assert not asyncio.run(execute_next_production_dispatch(lambda: Session(engine)))
        with Session(engine) as db:
            queued = db.scalars(select(WorkflowStep)).one()
            assert queued.state == "pending" and queued.attempt_count == 0
            assert not queued.output_payload
        with production_scope(str(org), "fixture-operator"):
            assert get_production_snapshot(run_id).dispatch_wait_reason is None
        _, voice, renderer, _ = offline_production_runtime
        assert not voice.synthesize_script.called and not renderer.render.called

    asyncio.run(automation_batches.resume_pending_automation_jobs())
    assert asyncio.run(execute_next_production_dispatch(lambda: Session(engine)))
    assert not asyncio.run(execute_next_production_dispatch(lambda: Session(engine)))
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(WorkflowRun)) == 1
        step = db.scalars(select(WorkflowStep)).one()
        assert run_id == str(step.workflow_run_id)
        assert step.attempt_count == 1
        assert step.state == "completed", step.output_payload.get("checkpoint", {}).get("error_message")
        assert db.scalars(select(RenderJob)).one().run_id == run_id
        if publish != "editorial":
            job = db.scalars(select(AutomationJob)).one()
            assert job.production_run_id == run_id and job.attempt == 1
            [(projected, _, _, publication)] = automation_batches._reconcile(db, db.get(AutomationBatch, batch_id))
            assert projected.state == "RENDERING"
            assert publication == "NOT_REQUESTED"

    publish_fixture = _install_publisher_fixture(
        app, engine, storage, monkeypatch,
        interrupt_transfer=publish == "editorial" and not lose_final_response,
        lose_final_response=lose_final_response,
        processing_delay=publish == "redis",
    ) if publish in {"redis", "editorial"} else None
    with serve(app) as base:
        storage.base = expected_origin = base
        monkeypatch.setattr(requests.sessions.Session, "request", _REQUEST)
        monkeypatch.setattr(requests.sessions.Session, "send", loopback_only)
        worker = RemoteRenderWorker(WorkerConfig(
            api_base_url=base, worker_id="desktop-a", worker_token=TOKEN_A,
            work_dir=tmp_path / "remote-worker", allow_loopback_http=True,
        ))
        try:
            if publish == "backup_restore":
                from app.application import technical_recheck
                from production.quality.technical_qc import technical_qc

                monkeypatch.setattr(technical_recheck, "get_artifact_storage", lambda: storage)
                with monkeypatch.context() as failed_check:
                    failed_check.setattr(technical_qc, "_inspect_audio", lambda _: None)
                    assert worker.run_once()
            else:
                assert worker.run_once()
            assert not worker.run_once()
        finally:
            worker.shutdown()
        with httpx.Client(base_url=base, trust_env=False) as client:
            org_header = {"X-Organization-ID": str(org)}
            path = f"/api/v1/production/runs/{run_id}"
            detail = client.get(path, headers=org_header)
            assert detail.status_code == 200, detail.text
            assert detail.json()["status"] == "NEEDS_REVIEW"
            if publish == "backup_restore":
                incomplete = detail.json()
                assert incomplete["quality_report"]["axes"]["technical"]["status"] == "NOT_EVALUATED"
                detail = client.post(path + "/technical-recheck", headers=org_header, json={
                    "expected_revision": incomplete["review_revision"],
                    "expected_quality_report_id": incomplete["quality_report"]["report_id"],
                    "expected_artifact_sha256": incomplete["render_artifact"]["checksum_sha256"],
                })
                assert detail.status_code == 200, detail.text
                assert detail.json()["quality_report"]["axes"]["technical"]["status"] in {"PASS", "WARN"}
            playback = client.get(path + "/playback", headers=org_header)
            assert playback.status_code == 200, playback.text
            url = playback.json()["playback_url"]
            assert url.startswith(base + "/test-objects/")
            assert client.get(url, headers={"Range": "bytes=0-31"}).status_code == 206
            media = client.get(url)
            assert media.status_code == 200
            output = tmp_path / "playback.mp4"
            output.write_bytes(media.content)
            assert sha256_file(output) == detail.json()["render_artifact"]["checksum_sha256"]
            probe = CanonicalFFmpegRenderer().probe(output)
            assert probe.has_video and probe.has_audio and (probe.width, probe.height) == (1080, 1920)
            if publish == "editorial":
                with Session(engine) as db:
                    workflow = db.get(WorkflowRun, uuid.UUID(run_id))
                    assert workflow.state == "DRAFT"
                    assert db.scalar(select(func.count()).select_from(PublicationAttempt)) == 0
                    assert db.scalar(select(func.count()).select_from(OutboxEvent).where(
                        OutboxEvent.event_type == "visionflow.publication_attempt.requested.v1",
                    )) == 0
                _assess_fixture_render(client, path, org_header, detail.json(), output)
                _publish_across_redis(engine, org, run_id, base, output, publish_fixture, emulate_old_upload=False,
                                      expected_transfers=1 if lose_final_response else 2)
                return
            _complete_operator_fixture(client, path, org_header, detail, output, engine, batch_id, publish,
                                       connection_ids, automation_batches, monkeypatch, publish_permission)
        if publish == "redis":
            with Session(engine) as db:
                asset = db.scalars(select(MediaAsset)).one()
                rights = asset.metadata_json["input_rights"]
                assert rights["visuals"] and rights["narration_checksums"]
                assert all(visual["attribution"] == "Fixture footage" for visual in rights["visuals"])
            _publish_across_redis(engine, org, run_id, base, output, publish_fixture, lose_stream=True)
            return
    _verify_operator_fixture(storage, engine, org, run_id, detail, output, publish, connection_ids, monkeypatch)


def _create_fixture_batch(app, batch_path, request_body, publish, monkeypatch):
    from test_remote_render_integration import serve

    with serve(app) as base, httpx.Client(base_url=base, trust_env=False) as client:
        headers = {"Idempotency-Key": uuid.uuid4().hex}
        if publish == "scheduled":
            start = Barrier(2, timeout=10)

            def submit_batch(_):
                start.wait()
                return client.post(batch_path, headers=headers, json=request_body)

            with ThreadPoolExecutor(max_workers=2) as workers:
                created, replay = workers.map(submit_batch, range(2))
            assert replay.status_code == 201, replay.text
            assert replay.json() == created.json()
        else:
            created = client.post(batch_path, headers=headers, json=request_body)
        assert created.status_code == 201, created.text
        result = created.json()
        assert result["execution_mode"] == "LOCAL_PRODUCTION"
        run_id = result["jobs"][0]["production_run_id"]
        batch_id = uuid.UUID(result["id"])
        assert client.post(batch_path, headers=headers, json={**request_body, "name": "Changed"}).status_code == 409
        assert client.post(batch_path, headers={"Idempotency-Key": uuid.uuid4().hex}, json={
            **request_body, "approval_policy": "AUTO_APPROVE",
        }).status_code == 422
        if not publish:
            invalid_batch = {**request_body, "items": [
                *request_body["items"],
                {"payload": {"title": "Invalid script", "scenes": [{"narration": "Valid scene", "scene_index": -1}] * 3,
                             "full_script": "Invalid scene index"}},
            ]}
            assert client.post(
                batch_path, headers={"Idempotency-Key": uuid.uuid4().hex}, json=invalid_batch,
            ).status_code == 422
            monkeypatch.setenv("VISIONFLOW_DURABLE_PRODUCTION", "0")
            assert client.post(batch_path, headers={"Idempotency-Key": uuid.uuid4().hex}, json=request_body).status_code == 503
            monkeypatch.setenv("VISIONFLOW_DURABLE_PRODUCTION", "1")
            monkeypatch.setenv("VISIONFLOW_RENDER_JOB_BACKEND", "memory")
            assert client.post(batch_path, headers={"Idempotency-Key": uuid.uuid4().hex}, json=request_body).status_code == 503
            monkeypatch.setenv("VISIONFLOW_RENDER_JOB_BACKEND", "postgres")
    return run_id, batch_id


def _complete_operator_fixture(client, path, org_header, detail, output, engine, batch_id, publish,
                               connection_ids, automation_batches, monkeypatch, publish_permission):
    approval = {
        "decision": "APPROVED", "reviewer": "ignored-client-identity",
        "notes": "Reviewed offline fixture and acknowledged incomplete axes.",
        "expected_revision": detail.json()["review_revision"],
        "expected_artifact_sha256": sha256_file(output),
    }
    stale = client.post(path + "/review", headers=org_header, json={
        **approval, "expected_artifact_sha256": "f" * 64,
    })
    assert stale.status_code == 400
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(PublishApproval)) == 0
    accepted = client.post(path + "/review", headers=org_header, json=approval)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["reviewer"] == "fixture-operator"
    if publish in {"scheduled", "redis"}:
        from app.routers import workflows

        def unexpected_direct_upload(*args, **kwargs):
            pytest.fail("A durable schedule must dispatch only through the outbox")

        monkeypatch.setattr(workflows, "_process_publication_attempt_in_background", unexpected_direct_upload)
        dispatch = automation_batches.dispatch_ready_automation_publications_once
        assert dispatch() == 0
        with Session(engine) as db:
            job = db.scalars(select(AutomationJob)).one()
            job.scheduled_publish_at = datetime.now(timezone.utc) - timedelta(minutes=1)
            db.commit()
        publish_permission["enabled"] = False
        assert dispatch() == 0
        with Session(engine) as db:
            assert db.scalar(select(func.count()).select_from(PublicationAttempt)) == 0
            assert db.scalar(select(AutomationJob.error_code)) == "PUBLISH_PERMISSION_REQUIRED"
        publish_permission["enabled"] = True
        start = Barrier(2, timeout=10)

        def dispatch_concurrently(_):
            start.wait()
            return dispatch()

        with ThreadPoolExecutor(max_workers=2) as workers:
            assert sorted(workers.map(dispatch_concurrently, range(2))) == [0, 1]
        assert dispatch() == 0
        with Session(engine) as db:
            [(job, _, _, publication)] = automation_batches._reconcile(db, db.get(AutomationBatch, batch_id))
            assert (job.state, job.error_code, publication) == ("PUBLISHING", None, "PUBLISHING")
    if publish:
        command = {"publisher_connection_id": str(connection_ids[0])}
        response = client.post(path + "/publish", headers=org_header, json=command)
        assert response.status_code == 200, response.text
        assert response.json()["provider_confirmed"] is False
        pending = client.get(path, headers=org_header).json()["youtube_publication"]
        assert pending == {"status": "PUBLISHING", "reason": "WAITING_FOR_PUBLISHER", "channel_name": "Fixture channel"}
        assert client.post(path + "/publish", headers=org_header, json=command).json() == response.json()
        assert client.post(path + "/publish", headers=org_header, json={
            "publisher_connection_id": str(connection_ids[1]),
        }).status_code == 409


def _verify_operator_fixture(storage, engine, org, run_id, detail, output, publish, connection_ids, monkeypatch):
    from types import SimpleNamespace

    from production import remote_render

    assert storage.puts == 1
    with Session(engine) as db:
        asset = db.scalars(select(MediaAsset)).one()
        rendered = db.scalars(select(RenderJob)).one()
        assert asset.organization_id == org
        assert asset.workflow_run_id == uuid.UUID(run_id)
        assert asset.object_key == rendered.output_artifact_ref
        assert asset.checksum_sha256 == sha256_file(output)
        assert asset.byte_size == output.stat().st_size
        assert asset.metadata_json["render_job_id"] == str(rendered.id)
        assert asset.metadata_json["review_revision"] == detail.json()["review_revision"]
        assert asset.metadata_json["quality_report_id"] == detail.json()["quality_report"]["report_id"]
        approval_row = db.scalars(select(PublishApproval)).one()
        assert approval_row.export_asset_id == asset.id
        workflow = db.get(WorkflowRun, uuid.UUID(run_id))
        assert workflow.state == ("PUBLISHING" if publish else "APPROVED")
        from app.infrastructure.workflow_progression_repository import SqlAlchemyWorkflowProgressionRepository
        assert SqlAlchemyWorkflowProgressionRepository(db)._approved_artifact_payload(workflow)["asset_id"] == str(asset.id)
        if publish:
            attempt = db.scalars(select(PublicationAttempt)).one()
            assert attempt.publisher_connection_id == connection_ids[0]
            assert attempt.state == "requested"
            event = db.scalars(select(OutboxEvent).where(
                OutboxEvent.event_type == "visionflow.publication_attempt.requested.v1",
            )).one()
            assert event.aggregate_id == attempt.id
            from app.routers import integrations
            monkeypatch.setattr(integrations, "_require_publisher_identity", lambda _: None)
            attempt.state = "uploading"
            attempt.lease_token = "fixture-lease"
            attempt.lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=5)
            db.commit()
            result = integrations.fail_youtube_publication_attempt_terminal(
                attempt.id, integrations.FailPublicationAttemptTerminalRequest(
                    organization_id=org, failure_code="UPLOAD_OUTCOME_UNKNOWN",
                ), identity=None, session=db,
            )
            assert result["state"] == "uploading"
            assert attempt.failure_code == "UPLOAD_RECONCILIATION_REQUIRED"
            assert workflow.state == "PUBLISHING"
            from fastapi import HTTPException
            from unittest.mock import Mock
            from app.application.youtube_access_token import YouTubeAccessToken
            from cryptography.fernet import Fernet
            monkeypatch.setenv("VISIONFLOW_PUBLISHER_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
            upload_url = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=fixture-session"
            upload_receipt = integrations.SaveYouTubeUploadSessionRequest(
                organization_id=org, publisher_connection_id=attempt.publisher_connection_id,
                lease_token="fixture-lease", session_url=upload_url,
            )
            integrations.save_youtube_upload_session(attempt.id, upload_receipt, identity=None, session=db)
            integrations.save_youtube_upload_session(attempt.id, upload_receipt, identity=None, session=db)
            upload_step = db.scalar(select(WorkflowStep).where(WorkflowStep.step_key == f"youtube_upload_session:{attempt.id}"))
            assert upload_url not in str(upload_step.output_payload)
            assert upload_step.output_payload["checksum"] == asset.checksum_sha256
            monkeypatch.setattr(integrations.PublisherTokenCipher, "from_env", lambda: None)
            monkeypatch.setattr(integrations.YouTubePublisherSettings, "from_env", lambda: None)
            monkeypatch.setattr(integrations.YouTubeAccessTokenRefresher, "refresh",
                                lambda *_: YouTubeAccessToken("fixture-access-token", 60))
            observation = {
                "id": "fixture-video",
                "snippet": {"channelId": "fixture-0"},
                "processingDetails": {"processingStatus": "processing"},
                "status": {"privacyStatus": "unlisted"},
            }
            provider = Mock(return_value=SimpleNamespace(status_code=200, json=lambda: {"items": [observation]}))
            monkeypatch.setattr(integrations.requests, "get", provider)
            completion = integrations.CompletePublicationAttemptRequest(
                organization_id=org, publisher_connection_id=attempt.publisher_connection_id,
                lease_token="fixture-lease", video_id="fixture-video",
                video_url="https://www.youtube.com/watch?v=fixture-video",
            )
            for processing, channel, privacy, reason in (
                ("processing", "fixture-0", "unlisted", "YOUTUBE_PROCESSING"),
                ("succeeded", "different-channel", "unlisted", "UPLOAD_RECONCILIATION_REQUIRED"),
                ("succeeded", "fixture-0", "private", "UPLOAD_RECONCILIATION_REQUIRED"),
            ):
                observation["processingDetails"]["processingStatus"] = processing
                observation["snippet"]["channelId"] = channel
                observation["status"]["privacyStatus"] = privacy
                with pytest.raises(HTTPException) as failure:
                    integrations.complete_youtube_publication_attempt(attempt.id, completion, identity=None, session=db)
                assert failure.value.status_code == 409
                assert attempt.state == "uploading" and attempt.external_video_id == "fixture-video"
                assert attempt.failure_code == reason
                assert workflow.state == "PUBLISHING"
            assert not integrations.reconcile_one_production_publication(db)
            attempt_id = attempt.id
            if publish == "scheduled":
                observation["processingDetails"]["processingStatus"] = "terminated"
                observation["status"]["privacyStatus"] = "unlisted"
                with pytest.raises(HTTPException) as stopped:
                    integrations.complete_youtube_publication_attempt(attempt_id, completion, identity=None, session=db)
                assert stopped.value.status_code == 409
                assert attempt.failure_code == "YOUTUBE_PROCESSING_FAILED" and attempt.external_video_id == "fixture-video"
                assert not attempt.lease_token and not attempt.lease_expires_at
                assert not integrations.reconcile_one_production_publication(db)
                with pytest.raises(HTTPException) as duplicate_upload:
                    integrations.claim_youtube_publication_attempt(attempt_id, integrations.ClaimPublicationAttemptRequest(
                        organization_id=org, supports_resume=True,
                    ), identity=None, session=db)
                assert duplicate_upload.value.status_code == 409
                integrations.fail_youtube_publication_attempt_terminal(
                    attempt_id, integrations.FailPublicationAttemptTerminalRequest(
                        organization_id=org, failure_code="UPLOAD_OUTCOME_UNKNOWN",
                    ), identity=None, session=db,
                )
                assert attempt.failure_code == "YOUTUBE_PROCESSING_FAILED"
                assert db.scalar(select(func.count()).select_from(PublicationAttempt)) == 1
                from app.domain.authorization import OrganizationRole

                permitted = {"value": False}
                monkeypatch.setattr(integrations, "SqlAlchemyOrganizationMembershipRepository", lambda _: SimpleNamespace(
                    find_role=lambda subject, organization_id: OrganizationRole.ADMINISTRATOR
                    if permitted["value"] and organization_id == org else None,
                ))
                identity = SimpleNamespace(subject="fixture-operator", email=None)
                recheck = integrations.RecheckYouTubeProcessingRequest(organization_id=org)
                with pytest.raises(HTTPException) as unauthorized:
                    integrations.recheck_youtube_processing(attempt_id, recheck, identity, db)
                assert unauthorized.value.status_code == 403
                permitted["value"] = True
                with pytest.raises(HTTPException) as still_stopped:
                    integrations.recheck_youtube_processing(attempt_id, recheck, identity, db)
                assert still_stopped.value.status_code == 409
                assert attempt.failure_code == "YOUTUBE_PROCESSING_FAILED"
                observation["processingDetails"]["processingStatus"] = "succeeded"
                finished = integrations.recheck_youtube_processing(attempt_id, recheck, identity, db)
                assert finished["state"] == "succeeded"
                requests_after_finish = provider.call_count
                assert integrations.recheck_youtube_processing(attempt_id, recheck, identity, db) == finished
                assert provider.call_count == requests_after_finish
                publish_step = db.scalar(select(WorkflowStep).where(WorkflowStep.step_key == "publish"))
                assert publish_step.output_payload["reconciliation"]["source"] == "operator_processing_recheck"
                assert publish_step.output_payload["reconciliation"]["artifact_sha256"] == asset.checksum_sha256
                return
            # Emulate an uploader that exited before reporting any video ID.
            attempt.external_video_id = attempt.external_url = attempt.failure_code = None
            attempt.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            db.commit()
            if publish == "backup_restore":
                expected_review = rendered.render_spec_json["run_snapshot"]["human_review"]
                event_id, asset_id = event.id, asset.id
                db.rollback()
                _restore_intake_fixture(engine, output.parent / "workflow.dump")
                with Session(engine) as restored:
                    saved = restored.get(PublicationAttempt, attempt_id)
                    assert saved.state == "uploading" and saved.external_video_id is None
                    assert restored.get(OutboxEvent, event_id).aggregate_id == attempt_id
                    workflow = restored.get(WorkflowRun, uuid.UUID(run_id))
                    repository = SqlAlchemyWorkflowProgressionRepository(restored)
                    assert repository._approved_artifact_payload(workflow)["asset_id"] == str(asset_id)
                    with production_scope(str(org), "fixture-operator"):
                        run = read_remote_run(run_id, restored)
                    assert run.human_review.model_dump(mode="json") == expected_review
                    assert run.review_revision == detail.json()["review_revision"]
                    assert run.render_artifact.checksum_sha256 == sha256_file(output)
                    restored_output = output.with_name("restored-playback.mp4")
                    storage.download_to(run.render_artifact.storage_ref, restored_output)
                    assert sha256_file(restored_output) == run.render_artifact.checksum_sha256
            probe_upload = Mock(return_value=SimpleNamespace(status_code=200, json=lambda: {"id": "fixture-video"}))
            monkeypatch.setattr(integrations.requests, "put", probe_upload)
            observation["processingDetails"]["processingStatus"] = "processing"
            observation["status"]["privacyStatus"] = "unlisted"
            with Session(engine) as recovery:
                assert integrations.reconcile_one_production_publication(recovery)
                saved = recovery.get(PublicationAttempt, attempt_id)
                assert saved.state == "uploading" and saved.lease_token is None
                assert saved.external_video_id == "fixture-video"
                assert saved.failure_code == "YOUTUBE_PROCESSING"
                assert probe_upload.call_args.args == (upload_url,)
                assert probe_upload.call_args.kwargs["data"] == b""
                assert probe_upload.call_args.kwargs["headers"]["Content-Range"] == f"bytes */{asset.byte_size}"
                assert not integrations.reconcile_one_production_publication(recovery)
                saved.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
                recovery.commit()
            observation["processingDetails"]["processingStatus"] = "succeeded"
            with Session(engine) as recovery:
                assert integrations.reconcile_one_production_publication(recovery)
                assert recovery.get(PublicationAttempt, attempt_id).state == "succeeded"
                assert recovery.get(WorkflowRun, uuid.UUID(run_id)).state == "PUBLISHED"
                step = recovery.scalar(select(WorkflowStep).where(WorkflowStep.step_key == "publish"))
                assert step.output_payload["verified_channel_id"] == "fixture-0"
                assert step.output_payload["verified_processing_status"] == "succeeded"
                assert step.output_payload["verified_privacy_status"] == "unlisted"
                assert not integrations.reconcile_one_production_publication(recovery)
            probe_upload.assert_called_once()
            return
    with production_scope(str(org), "fixture-operator"):
        remote_render.cancel_remote_render(run_id)
    with Session(engine) as db:
        assert db.scalars(select(PublishApproval)).one().decision == "revoked"
        assert db.scalar(select(WorkflowStep.state).where(WorkflowStep.step_key == "production_approval")) == "revoked"
        assert db.get(WorkflowRun, uuid.UUID(run_id)).state == "CANCELED"


def _restore_intake_fixture(engine, archive):
    schema = engine.get_execution_options()["schema_translate_map"][None]
    prefix = "vf_intake_"
    suffix = schema.removeprefix(prefix)
    assert schema == prefix + uuid.UUID(hex=suffix).hex
    url = engine.url
    assert url.host in {"localhost", "127.0.0.1", "::1"}
    env = {name: value for name, value in os.environ.items() if not name.upper().startswith("PG")}
    env.update(PGHOST=url.host, PGPORT=str(url.port or 5432), PGDATABASE=url.database,
               PGUSER=url.username or "postgres", PGPASSWORD=url.password or "", PGCONNECT_TIMEOUT="5",
               PGSSLMODE=url.query.get("sslmode", "prefer"))

    def run_tool(name, *args):
        command = shutil.which(name) or str(Path("C:/Program Files/PostgreSQL/18/bin") / f"{name}.exe")
        result = subprocess.run([command, *args], env=env, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr

    run_tool("pg_dump", "--format=custom", "--schema", schema, "--no-owner", "--no-acl", "--file", str(archive))
    with engine.begin() as db:
        db.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    run_tool("pg_restore", "--exit-on-error", "--single-transaction", "--no-owner", "--no-acl",
             "--dbname", url.database, str(archive))


def _assess_fixture_render(client, path, headers, run, output):
    report = run["quality_report"]
    observed = report["details"]["render_observations"]
    assert observed["artifact_sha256"] == sha256_file(output)
    assert observed["review_revision"] == run["review_revision"]
    assert report["axes"]["story"]["status"] == "NOT_EVALUATED"
    assert report["axes"]["visual"]["status"] == "NOT_EVALUATED"
    assert all(len(scene["frames"]) == 3 and scene["audio_coverage"] > 0.95 for scene in observed["scenes"])
    assert all(len(frame["sha256"]) == 64 for scene in observed["scenes"] for frame in scene["frames"])
    payload = {
        "expected_revision": run["review_revision"], "expected_artifact_sha256": sha256_file(output),
        "expected_quality_report_id": report["report_id"],
        "story_observation": "Fixture reviewer compared the open and closing scene.",
        "story_delivers": True, "factual_basis": "SOURCE_REVIEWED",
        "factual_observation": "Fixture reviewer compared narration to the provided fixture source.",
        "factual_review_complete": True,
        "scenes": [{"scene_index": scene["scene_index"], "visual_observation": "Fixture reviewer watched scene playback.",
                    "visual_matches": True} for scene in observed["scenes"]],
    }
    endpoint = path + "/editorial-assessment"
    assert client.post(endpoint, headers=headers, json={**payload, "expected_artifact_sha256": "f" * 64}).status_code == 409
    assert client.post(endpoint, headers=headers, json={
        **payload, "scenes": [payload["scenes"][0], payload["scenes"][0]],
    }).status_code == 409
    response = client.post(endpoint, headers=headers, json=payload)
    assert response.status_code == 200, response.text
    checked = response.json()
    assert checked["quality_report"]["details"]["editorial_assessment"]["reviewed_by"] == "fixture-operator"
    assert checked["human_review"] is None
    assert checked["youtube_publication"]["status"] == "PUBLISHING", checked["quality_report"]
    assert client.post(endpoint, headers=headers, json=payload).status_code == 409


def _install_publisher_fixture(app, engine, storage, monkeypatch, *, interrupt_transfer=False,
                               lose_final_response=False, processing_delay=False):
    from types import SimpleNamespace

    from cryptography.fernet import Fernet
    from fastapi import Request, Response
    from app.application.youtube_access_token import YouTubeAccessToken
    from app.core.oidc import VerifiedIdentity
    from app.routers import auth, integrations

    transfers = []
    sessions_opened = []
    processing = {"status": "processing" if processing_delay else "succeeded"}
    session_url = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=fixture-session"
    monkeypatch.setenv("VISIONFLOW_PUBLISHER_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("VISIONFLOW_PUBLISHER_WORKER_SUBJECT", "fixture-publisher")
    app.include_router(integrations.router, prefix="/api/v1")
    fixture_identity = app.dependency_overrides[auth.require_identity]

    def resolve_fixture_identity(request: Request):
        if request.headers.get("authorization") == "Bearer fixture-service-token":
            return VerifiedIdentity(subject="fixture-publisher", email=None, display_name=None, scopes=["publish:execute"])
        return fixture_identity()

    app.dependency_overrides[auth.require_identity] = resolve_fixture_identity
    monkeypatch.setattr(integrations.PrivateObjectPreviewIssuer, "from_env", lambda: SimpleNamespace(
        issue_final_export=lambda *, workflow_run_id, object_key: SimpleNamespace(
            download_url=storage.presigned_download(object_key), expires_in_seconds=60,
        ),
    ))
    monkeypatch.setattr(integrations.YouTubePublisherSettings, "from_env", lambda: None)
    monkeypatch.setattr(integrations.YouTubeAccessTokenRefresher, "refresh",
                        lambda *_: YouTubeAccessToken("fixture-access-token", 60))
    monkeypatch.setattr(integrations.requests, "get", lambda *_args, **_kwargs: SimpleNamespace(
        status_code=200, json=lambda: {"items": [{
            "id": "fixture-video", "snippet": {"channelId": "fixture-0"},
            "processingDetails": {"processingStatus": processing["status"]}, "status": {"privacyStatus": "unlisted"},
        }]},
    ))

    @app.post("/api/v1/auth/token")
    def fake_service_token():
        return {"access_token": "fixture-service-token"}

    @app.post("/test-youtube")
    async def initiate(request: Request):
        metadata = await request.json()
        assert metadata["status"]["privacyStatus"] == "unlisted"
        sessions_opened.append(session_url)
        return Response(headers={"Location": session_url})

    @app.put("/test-youtube")
    async def upload(request: Request):
        body = await request.body()
        with Session(engine) as db:
            attempt = db.scalars(select(PublicationAttempt)).one()
            assert attempt.state == "uploading"
            receipt = db.scalars(select(WorkflowStep).where(
                WorkflowStep.step_key == f"youtube_upload_session:{attempt.id}",
            )).one()
            assert receipt.state == "recorded"
            size = receipt.output_payload["byte_size"]
        if lose_final_response:
            if not transfers:
                assert len(body) == size
                transfers.append(body)
                return Response(status_code=503)
            assert not body
            assert request.headers["Content-Range"] == f"bytes */{size}"
            return {"id": "fixture-video"}
        if interrupt_transfer:
            offset = size // 2
            if not transfers:
                assert len(body) == size
                transfers.append(body[:offset])
                return Response(status_code=503)
            if not body:
                assert request.headers["Content-Range"] == f"bytes */{size}"
                return Response(status_code=308, headers={"Range": f"bytes=0-{offset - 1}"})
            assert request.headers["Content-Range"] == f"bytes {offset}-{size - 1}/{size}"
            assert len(body) == size - offset
        else:
            assert len(body) == size
        transfers.append(body)
        return {"id": "fixture-video"}

    return sessions_opened, transfers, processing


def _publish_across_redis(engine, org, run_id, base, output, publisher_fixture, *, emulate_old_upload=True,
                          lose_stream=False, expected_transfers=1):
    import sys
    from urllib.parse import urlsplit

    from redis import Redis
    from app.application.publish_outbox import PublishOutbox
    from app.infrastructure.outbox_repository import PUBLICATION_REDELIVERY_DELAY, SqlAlchemyOutboxRepository
    from app.infrastructure.redis_stream_publisher import RedisStreamEventPublisher

    url = os.environ["VISIONFLOW_TEST_REDIS_URL"]
    parsed = urlsplit(url)
    assert parsed.scheme == "redis" and parsed.hostname == "127.0.0.1" and parsed.port
    stream, group, dead_letter = [f"fixture:{uuid.uuid4()}" for _ in range(3)]
    worker_dir = Path(__file__).resolve().parents[1] / "services" / "publisher-worker"
    runner = """
import os
import requests
import consumer
base = os.environ['VISIONFLOW_CONTROL_PLANE_URL'].split('/api/v1')[0]
request = requests.Session.request
def local_request(self, method, url, *args, **kwargs):
    self.trust_env = False
    if url.startswith('https://www.googleapis.com/upload/youtube/v3/videos?'):
        if os.environ.get('VISIONFLOW_FIXTURE_INTERRUPT') == '1' and method == 'PUT' and kwargs.get('data') == b'':
            os._exit(27)
        url = base + '/test-youtube'
    if not url.startswith(base + '/'):
        raise AssertionError('Unexpected non-fixture destination')
    return request(self, method, url, *args, **kwargs)
requests.Session.request = local_request
consumer.main(once=True)
"""
    with Redis.from_url(url, decode_responses=True) as redis:
        try:
            with Session(engine) as db:
                repository = SqlAlchemyOutboxRepository(db)
                relay = PublishOutbox(repository, RedisStreamEventPublisher(redis, stream))
                assert relay.execute() > 0
                db.commit()
                assert relay.execute() == 0
                attempt = db.scalars(select(PublicationAttempt)).one()
                assert attempt.state == "requested"
                attempt_id = attempt.id
                if lose_stream:
                    original_event = db.scalars(select(OutboxEvent).where(OutboxEvent.aggregate_id == attempt_id)).one()
                    event_id = original_event.id
                    assert original_event.published_at is not None
                    redis.delete(stream)
                    assert relay.execute() == 0 and redis.xlen(stream) == 0
                    original_event.published_at = datetime.now(timezone.utc) - PUBLICATION_REDELIVERY_DELAY - timedelta(seconds=1)
                    db.commit()
                    assert relay.execute() == 1
                    db.commit()
                    assert relay.execute() == 0
                    [(_, recovered)] = redis.xrange(stream)
                    assert recovered["event_id"] == str(event_id)
                    assert recovered["aggregate_id"] == str(attempt_id)
                if emulate_old_upload:
                    attempt.state = "claimed"
                    attempt.lease_token = "expired-old-worker"
                    attempt.lease_expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
                    db.commit()
                    with pytest.raises(ValueError, match="not eligible"):
                        repository.requeue_unstarted_publication(attempt_id)
                    event = db.scalars(select(OutboxEvent).where(OutboxEvent.aggregate_id == attempt_id)).one()
                    event.published_at = datetime.now(timezone.utc) - PUBLICATION_REDELIVERY_DELAY - timedelta(seconds=1)
                    db.commit()
                    attempt.lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=1)
                    db.commit()
                    assert relay.execute() == 0
                    attempt.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
                    db.commit()
                    assert len(repository.claim_pending(50)) == 1
                    db.rollback()
                    attempt.state = "uploading"
                    db.commit()
                    assert relay.execute() == 0
            events = redis.xrange(stream)
            [publication_event] = [fields for _, fields in events if
                                   fields["event_type"] == "visionflow.publication_attempt.requested.v1"]
            assert json.loads(publication_event["payload"])["organization_id"] == str(org)
            redis.xgroup_create(stream, group, id="0-0")
            redis.xreadgroup(group, "interrupted-worker", {stream: ">"}, count=len(events))
            redis.xadd(stream, publication_event)  # At-least-once delivery may duplicate a committed event.
            worker_env = {**os.environ, "REDIS_URL": url, "VISIONFLOW_EVENTS_STREAM": stream,
                          "VISIONFLOW_PUBLISHER_CONSUMER_GROUP": group, "VISIONFLOW_PUBLISHER_DLQ_STREAM": dead_letter,
                          "VISIONFLOW_PUBLISHER_CONSUMER_NAME": "restarted-worker", "VISIONFLOW_PUBLISHER_CLAIM_IDLE_MS": "0",
                          "VISIONFLOW_CONTROL_PLANE_URL": base + "/api/v1", "VISIONFLOW_PUBLISHER_CLIENT_ID": "fixture",
                          "VISIONFLOW_PUBLISHER_CLIENT_SECRET": "fixture-only", "VISIONFLOW_AUTH_AUDIENCE": "fixture"}
            if not emulate_old_upload:
                interrupted = subprocess.run(
                    [sys.executable, "-c", runner], cwd=worker_dir, capture_output=True, text=True, timeout=30,
                    env={**worker_env, "VISIONFLOW_FIXTURE_INTERRUPT": "1",
                         "VISIONFLOW_PUBLISHER_CONSUMER_NAME": "first-worker"},
                )
                assert interrupted.returncode == 27, interrupted.stderr
                assert redis.xpending(stream, group)["pending"] > 0
                redis.delete(stream)
                with Session(engine) as db:
                    attempt = db.get(PublicationAttempt, attempt_id)
                    assert attempt.state == "uploading" and attempt.lease_token
                    event = db.get(OutboxEvent, uuid.UUID(publication_event["event_id"]))
                    event.published_at = datetime.now(timezone.utc) - PUBLICATION_REDELIVERY_DELAY - timedelta(seconds=1)
                    attempt.lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=1)
                    db.commit()
                    relay = PublishOutbox(SqlAlchemyOutboxRepository(db), RedisStreamEventPublisher(redis, stream))
                    assert relay.execute() == 0 and redis.xlen(stream) == 0
                    attempt.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
                    db.commit()
                    assert relay.execute() == 1
                    db.commit()
                    [(_, recovered)] = redis.xrange(stream)
                    assert recovered["event_id"] == publication_event["event_id"]
                    assert recovered["aggregate_id"] == str(attempt_id)
                redis.xgroup_create(stream, group, id="0-0")
            process = subprocess.run(
                [sys.executable, "-c", runner], cwd=worker_dir, capture_output=True, text=True, timeout=30,
                env=worker_env,
            )
            assert process.returncode == 0, process.stderr
            assert redis.xpending(stream, group)["pending"] == 0
            assert redis.xlen(dead_letter) == 0
            sessions_opened, transfers, processing = publisher_fixture
            assert len(sessions_opened) == 1
            assert len(transfers) == expected_transfers
            assert b"".join(transfers) == output.read_bytes()
            with Session(engine) as db:
                if processing["status"] == "processing":
                    from app.routers.integrations import reconcile_one_production_publication

                    attempt = db.get(PublicationAttempt, attempt_id)
                    assert attempt.state == "uploading" and attempt.external_video_id == "fixture-video"
                    assert attempt.failure_code == "YOUTUBE_PROCESSING"
                    attempt.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
                    db.commit()
                    processing["status"] = "succeeded"
                    assert reconcile_one_production_publication(db)
                assert db.get(PublicationAttempt, attempt_id).state == "succeeded"
                assert db.get(WorkflowRun, uuid.UUID(run_id)).state == "PUBLISHED"
                assert db.scalar(select(WorkflowStep.state).where(
                    WorkflowStep.step_key == f"youtube_upload_session:{attempt_id}",
                )) == "recorded"
        finally:
            redis.delete(stream, dead_letter)


def test_export_rejects_foreign_owner_and_rollback_leaves_no_asset(intake_database):
    from app.infrastructure.production_export_repository import record_verified_production_export
    from production.contracts import RenderArtifact

    engine, org, other = intake_database
    command, run = _intake(org)
    with Session(engine) as db:
        workflow_id = SqlAlchemyProductionWorkflowRepository(db).accept(
            replace(command, input_payload={"production_intake": True}), run,
        )
        db.commit()
        run.id = str(workflow_id)
        run.render_artifact = RenderArtifact(
            run_id=run.id, duration_seconds=4, output_path_ref="offline", storage_ref="test/verified.mp4",
            checksum_sha256="a" * 64, file_size_bytes=100,
        )
        foreign = run.model_copy(update={"organization_id": str(other)})
        render_job_id = uuid.uuid4()
        with pytest.raises(ValueError, match="OUTPUT_WORKFLOW_OWNER_MISMATCH"):
            record_verified_production_export(db, foreign, render_job_id)
        db.rollback()
        record_verified_production_export(db, run, render_job_id)
        assert db.scalar(select(func.count()).select_from(MediaAsset)) == 1
        db.rollback()
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(MediaAsset)) == 0


def test_claim_is_exclusive_and_expired_owner_cannot_checkpoint(intake_database):
    engine, org, _ = intake_database
    command, run = _intake(org)
    with Session(engine) as owner, Session(engine) as other:
        repo = SqlAlchemyProductionWorkflowRepository(owner)
        competitor = SqlAlchemyProductionWorkflowRepository(other)
        workflow_id = repo.accept(command, run)
        owner.commit()
        first = repo.claim()
        assert first and first.snapshot.id == str(workflow_id)
        assert competitor.claim() is None  # Row is still locked by the first claim.
        other.rollback()
        owner.commit()
        assert competitor.claim() is None  # Row is unlocked, but its lease is active.
        other.rollback()
        invalid = first.snapshot.model_copy(deep=True)
        invalid.execution_intent.actor_id = "different-actor"
        with pytest.raises(ValueError, match="does not match"):
            repo.checkpoint(first, invalid)
        owner.rollback()
        snapshot = first.snapshot.model_copy(deep=True)
        snapshot.progress_pct = 5
        repo.checkpoint(first, snapshot)
        owner.commit()
        _expire_dispatch(other)
        recovered = competitor.claim()
        assert recovered and recovered.attempt == 2
        assert recovered.snapshot.id == str(workflow_id)
        assert recovered.snapshot.progress_pct == 5
        other.commit()
        with pytest.raises(PermissionError, match="lease lost"):
            repo.checkpoint(first, snapshot)


def test_expired_provider_stage_requires_reconciliation(intake_database):
    engine, org, _ = intake_database
    command, run = _intake(org)
    with Session(engine) as db:
        repo = SqlAlchemyProductionWorkflowRepository(db)
        repo.accept(command, run)
        db.commit()
        claim = repo.claim()
        assert claim
        snapshot = claim.snapshot.model_copy(deep=True)
        next(stage for stage in snapshot.stages if stage.stage_name == "research_story").status = StageStatus.RUNNING
        repo.checkpoint(claim, snapshot)
        _expire_dispatch(db)
        assert repo.claim() is None
        db.commit()
        step = db.scalar(select(WorkflowStep))
        assert step.state == "reconciliation_required"
        assert step.attempt_count == 1


def test_repeated_scheduled_idea_persists_operator_reason_without_downstream_work(
    intake_database, offline_production_runtime, monkeypatch,
):
    from app.application.production_dispatch import execute_next_production_dispatch
    from app.application.production_intake import stage_production_run
    from production import orchestrator as module
    from production.contracts import StoryPlan

    engine, org, _ = intake_database
    monkeypatch.setattr("production.remote_render.remote_render_enabled", lambda: True)
    monkeypatch.setattr(module.story_planner, "generate_story_plan", lambda **_: StoryPlan(
        angle="Cách bánh răng quay!", audience_promise="Fixture", hook_mechanism="Fixture",
    ))
    request = AutoVideoRequest(request_id="scheduled", instruction="Explain an everyday mechanism", overrides={
        "editorial_schedule": {"version": 1}, "recent_scheduled_angles": ["CÁCH BÁNH RĂNG QUAY"],
        "require_remote_render": True,
    })
    with production_scope(str(org), "fixture-operator"), Session(engine) as db:
        run = stage_production_run(db, request, "fixture-schedule-duplicate", key_scope="channel-schedule")
        db.commit()
    assert asyncio.run(execute_next_production_dispatch(lambda: Session(engine)))
    assert not asyncio.run(execute_next_production_dispatch(lambda: Session(engine)))
    with Session(engine) as db:
        restored = SqlAlchemyProductionWorkflowRepository(db).get_snapshot(org, uuid.UUID(run.id))
        assert restored.status == ProductionRunStatus.FAILED
        stages = {stage.stage_name: stage for stage in restored.stages}
        assert stages["research_story"].error_code == "SCHEDULED_IDEA_ALREADY_USED"
        assert stages["script_generation"].status == StageStatus.PENDING
        assert db.scalar(select(func.count()).select_from(RenderJob)) == 0
        assert db.scalar(select(func.count()).select_from(PublicationAttempt)) == 0
    _, voice, renderer, _ = offline_production_runtime
    assert not voice.synthesize_script.called and not renderer.render.called


@pytest.mark.parametrize("remote", [False, True])
def test_worker_renders_claimed_script_and_commits_artifact_after_api_session_exits(
    intake_database, offline_production_runtime, monkeypatch, remote,
):
    from app.application.production_dispatch import execute_next_production_dispatch
    from production import remote_render
    from production.repositories.run_repository import run_repository
    from test_remote_render_integration import HttpObjectStorage

    engine, org, _ = intake_database
    if remote:
        monkeypatch.setattr(remote_render, "remote_render_enabled", lambda: True)
        storage = HttpObjectStorage()
        monkeypatch.setattr(remote_render, "get_artifact_storage", lambda: storage)
    command, _ = _intake(org)
    with production_scope(str(org), "fixture-operator"):
        request = AutoVideoRequest(
            request_id="claimed-script", input_mode=InputMode.SCRIPT,
            raw_script="Nhìn bánh răng quay.", language="vi", target_duration_sec=5,
        )
        run = orchestrator.build_run(request, "temporary")
    with Session(engine) as db:
        workflow_id = SqlAlchemyProductionWorkflowRepository(db).accept(command, run)
        db.commit()

    assert asyncio.run(execute_next_production_dispatch(lambda: Session(engine)))
    assert not asyncio.run(execute_next_production_dispatch(lambda: Session(engine)))
    with Session(engine) as db:
        step = db.scalar(select(WorkflowStep))
        assert step.state == "completed"
        result = ProductionRun.model_validate(step.output_payload["checkpoint"])
        assert result.id == str(workflow_id)
        if remote:
            assert result.status == ProductionRunStatus.WAITING_FOR_RENDER_WORKER, result.error_message
            job = db.scalars(select(RenderJob)).one()
            assert job.run_id == result.id
            assert job.render_spec_json["run_snapshot"]["organization_id"] == str(org)
            assert next(stage for stage in result.stages if stage.stage_name == "render_handoff").output_json == {
                "remote_job_id": str(job.id), "state": "HANDOFF_ACCEPTED",
            }
            assert storage.objects
            assert run_repository.get(result.id) is None
        else:
            assert result.status == ProductionRunStatus.NEEDS_REVIEW, result.error_message
            assert result.quality_report.score is None
            output = Path(result.render_artifact.internal_file_path)
            assert sha256_file(output) == result.render_artifact.checksum_sha256
    _, voice, renderer, _ = offline_production_runtime
    assert voice.synthesize_script.call_count == 1
    assert renderer.render.call_count == (0 if remote else 1)
