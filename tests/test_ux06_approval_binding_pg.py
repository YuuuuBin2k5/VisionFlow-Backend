"""UX-06 PostgreSQL integration tests: revision/checksum-bound approval, video-changed-after-approval, and retries."""
from __future__ import annotations

import hashlib
import os
import sys
import uuid
from pathlib import Path

import pytest
from alembic import command as alembic_command
from alembic.config import Config
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

BACKEND_ROOT = Path(__file__).resolve().parents[1]
CONTROL_PLANE_ROOT = BACKEND_ROOT / "services" / "control-plane"
for path in (str(BACKEND_ROOT), str(CONTROL_PLANE_ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

from app.application.advance_workflow import AdvanceWorkflow, AdvanceWorkflowCommand, WorkflowStateConflict
from app.application.begin_manual_publish import BeginManualPublish, BeginManualPublishCommand
from app.application.manual_approval import ApproveManualReviewCommand, ManualApproval
from app.application.production_publication import request_production_publication
from app.domain.workflow import WorkflowState
from app.infrastructure.models import (
    MediaAsset,
    Organization,
    OrganizationMembership,
    OutboxEvent,
    PublicationAttempt,
    PublishApproval,
    PublisherConnection,
    RenderJob,
    User,
    VideoProject,
    WorkflowRun,
    WorkflowStep,
)
from app.infrastructure.production_export_repository import record_verified_production_export
from app.infrastructure.workflow_progression_repository import SqlAlchemyWorkflowProgressionRepository
from production.contracts import (
    AutoVideoRequest,
    ProductionRun,
    ProductionRunStatus,
    QualityAxisReport,
    QualityReport,
    QualityStatus,
    RenderArtifact,
)
from production.human_review import HumanReviewError, HumanReviewService
from production.review_actions import edit_run
from production.tenant_scope import production_scope


@pytest.fixture
def isolated_pg(monkeypatch, tmp_path):
    raw_url = os.getenv("VISIONFLOW_TEST_POSTGRES_URL")
    if not raw_url:
        pytest.skip("VISIONFLOW_TEST_POSTGRES_URL is required for PostgreSQL UX-06 integration tests")
    if not any(host in raw_url for host in ("127.0.0.1", "localhost")):
        pytest.fail("VISIONFLOW_TEST_POSTGRES_URL must target localhost for isolated test schemas")

    schema = f"vf_ux06_{uuid.uuid4().hex}"
    admin_engine = create_engine(raw_url)
    with admin_engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))

    sep = "&" if "?" in raw_url else "?"
    scoped_url = f"{raw_url}{sep}options=-csearch_path={schema}"
    engine = create_engine(scoped_url)
    monkeypatch.setenv("VISIONFLOW_ALLOW_INSECURE_DB", "true")
    monkeypatch.setenv("DATABASE_URL", scoped_url)
    monkeypatch.setenv("MIGRATION_DATABASE_URL", scoped_url)
    monkeypatch.setenv("VISIONFLOW_RENDER_TARGET", "REMOTE_PERSONAL_WORKER")
    monkeypatch.setenv("VISIONFLOW_RENDER_JOB_BACKEND", "postgres")
    monkeypatch.setenv("VISIONFLOW_DURABLE_PRODUCTION", "1")

    cfg = Config(str(CONTROL_PLANE_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(CONTROL_PLANE_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", scoped_url)
    alembic_command.upgrade(cfg, "head")

    import app.application.production_publication as pub_module
    import app.infrastructure.database as db_module

    if hasattr(db_module.get_engine, "cache_clear"):
        db_module.get_engine.cache_clear()
    monkeypatch.setattr(db_module, "get_engine", lambda: engine)
    monkeypatch.setattr(pub_module, "get_engine", lambda: engine)
    try:
        yield engine, tmp_path
    finally:
        engine.dispose()
        with admin_engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin_engine.dispose()


def _seed_durable_production_run(engine, sha_hex: str, revision: int = 1):
    org_id = uuid.uuid4()
    workflow_id = uuid.uuid4()
    job_id = uuid.uuid4()
    conn_id = uuid.uuid4()
    other_conn_id = uuid.uuid4()
    storage_ref = f"visionflow/production/attempts/{job_id}/1/{sha_hex}.mp4"
    run = ProductionRun(
        id=str(workflow_id),
        organization_id=str(org_id),
        review_revision=revision,
        request=AutoVideoRequest(request_id="req-ux06", instruction="UX-06 test video"),
        status=ProductionRunStatus.NEEDS_REVIEW,
        render_artifact=RenderArtifact(
            run_id=str(workflow_id),
            output_path_ref=storage_ref,
            storage_ref=storage_ref,
            duration_seconds=8.0,
            width=1080,
            height=1920,
            fps=30.0,
            video_codec="h264",
            audio_codec="aac",
            file_size_bytes=4096,
            checksum_sha256=sha_hex,
        ),
        quality_report=QualityReport(
            report_id=f"qc-{uuid.uuid4().hex[:8]}",
            run_id=str(workflow_id),
            stage_name="final_qc",
            overall_status=QualityStatus.NOT_EVALUATED,
            axes={"technical": QualityAxisReport(status=QualityStatus.PASS)},
        ),
    )
    with Session(engine) as session:
        org = Organization(id=org_id, slug=f"ux06-{org_id.hex[:8]}", name="UX-06 Test Org")
        session.add(org)
        session.flush()
        project = VideoProject(organization_id=org_id, title="UX-06 Video", brief="Test approval binding")
        session.add(project)
        session.flush()
        wf = WorkflowRun(
            id=workflow_id,
            project_id=project.id,
            state=WorkflowState.DRAFT.value,
            idempotency_key=f"ux06-{workflow_id.hex}",
            input_payload={"production_intake": True},
        )
        session.add(wf)
        session.add(
            PublisherConnection(
                id=conn_id,
                organization_id=org_id,
                provider="youtube",
                provider_account_id="UC_UX06_PRIMARY",
                display_name="Primary Channel",
                encrypted_refresh_token="enc",
                scopes={"scope": "youtube.upload"},
                status="active",
                connected_by_subject="oidc|operator-1",
            )
        )
        session.add(
            PublisherConnection(
                id=other_conn_id,
                organization_id=org_id,
                provider="youtube",
                provider_account_id="UC_UX06_OTHER",
                display_name="Other Channel",
                encrypted_refresh_token="enc",
                scopes={"scope": "youtube.upload"},
                status="active",
                connected_by_subject="oidc|operator-1",
            )
        )
        job = RenderJob(
            id=job_id,
            run_id=str(workflow_id),
            status="COMPLETED",
            priority=100,
            render_spec_version="canonical-v1",
            render_spec_json={"run_snapshot": run.model_dump(mode="json")},
            render_input_hash=hashlib.sha256(b"spec-v1").hexdigest(),
            attempt=1,
            max_attempts=3,
            retryable=False,
            output_artifact_ref=storage_ref,
            idempotency_key=f"job-{job_id.hex}",
        )
        session.add(job)
        session.flush()
        record_verified_production_export(session, run, job_id)
        session.commit()
    return org_id, workflow_id, job_id, conn_id, other_conn_id, run


def test_production_approval_retry_and_publish_idempotency_in_postgres(isolated_pg):
    engine, tmp_path = isolated_pg
    sha_v1 = "a" * 64
    org_id, wf_id, _, conn_id, other_conn_id, run = _seed_durable_production_run(engine, sha_v1, revision=1)
    service = HumanReviewService(tmp_path / "reviews")

    with production_scope(str(org_id), "oidc|reviewer-1"):
        # Stale approval rejected before commit
        with pytest.raises(HumanReviewError, match="STALE_REVIEW"):
            service.submit_review(
                run.id, "oidc|reviewer-1", decision="APPROVED", notes="Checked MP4",
                expected_revision=0, expected_artifact_sha256=sha_v1,
            )
        with pytest.raises(HumanReviewError, match="STALE_REVIEW"):
            service.submit_review(
                run.id, "oidc|reviewer-1", decision="APPROVED", notes="Checked MP4",
                expected_revision=1, expected_artifact_sha256="b" * 64,
            )

        # Valid approval commits once
        first = service.submit_review(
            run.id, "oidc|reviewer-1", decision="APPROVED", notes="Checked MP4 bytes and audio",
            expected_revision=1, expected_artifact_sha256=sha_v1,
        )
        # Retrying identical approval (e.g. lost HTTP response) returns the exact same decision
        retried = service.submit_review(
            run.id, "oidc|reviewer-1", decision="APPROVED", notes="Checked MP4 bytes and audio",
            expected_revision=1, expected_artifact_sha256=sha_v1,
        )
        assert retried.review_id == first.review_id
        assert retried.approved_at == first.approved_at

        # Stale publish (wrong revision or wrong checksum) is blocked with 0 attempts created
        with pytest.raises(WorkflowStateConflict, match="STALE_PUBLISH"):
            request_production_publication(run.id, conn_id, expected_revision=2, expected_artifact_sha256=sha_v1)
        with pytest.raises(WorkflowStateConflict, match="STALE_PUBLISH"):
            request_production_publication(run.id, conn_id, expected_revision=1, expected_artifact_sha256="b" * 64)

        with Session(engine) as db:
            assert db.scalar(select(func.count()).select_from(PublicationAttempt)) == 0

        # Valid publish creates exactly 1 attempt + 1 publication outbox event
        pub1 = request_production_publication(run.id, conn_id, expected_revision=1, expected_artifact_sha256=sha_v1)
        assert pub1["status"] == "PUBLISHING"
        assert pub1["provider_confirmed"] is False
        assert pub1["approved_revision"] == 1
        assert pub1["approved_artifact_sha256"] == sha_v1

        # Re-sending identical publish (lost response / double-click) returns the exact same attempt
        pub2 = request_production_publication(run.id, conn_id, expected_revision=1, expected_artifact_sha256=sha_v1)
        assert pub2 == pub1

        # Late retried approval after PUBLISHING started still replays idempotently without crashing
        late_review = service.submit_review(
            run.id, "oidc|reviewer-1", decision="APPROVED", notes="Checked MP4 bytes and audio",
            expected_revision=1, expected_artifact_sha256=sha_v1,
        )
        assert late_review.review_id == first.review_id

        # Switching channel on an active publication is rejected
        with pytest.raises(WorkflowStateConflict, match="another connection"):
            request_production_publication(run.id, other_conn_id, expected_revision=1, expected_artifact_sha256=sha_v1)

    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(PublishApproval)) == 1
        assert db.scalar(select(func.count()).select_from(PublicationAttempt)) == 1
        pub_events = db.scalar(
            select(func.count()).select_from(OutboxEvent).where(
                OutboxEvent.event_type == "visionflow.publication_attempt.requested.v1"
            )
        )
        assert pub_events == 1


def test_video_changed_after_approval_blocks_publication_in_postgres(isolated_pg):
    engine, tmp_path = isolated_pg
    sha_v1 = "1" * 64
    sha_v2 = "2" * 64
    org_id, wf_id, job_id, conn_id, _, run = _seed_durable_production_run(engine, sha_v1, revision=1)
    service = HumanReviewService(tmp_path / "reviews")

    with production_scope(str(org_id), "oidc|reviewer-1"):
        service.submit_review(
            run.id, "oidc|reviewer-1", decision="APPROVED", notes="Approved v1",
            expected_revision=1, expected_artifact_sha256=sha_v1,
        )

        # Case A: a newer MediaAsset final_export arrives after approval without revoking PublishApproval directly
        with Session(engine) as db:
            db.add(
                MediaAsset(
                    organization_id=org_id,
                    workflow_run_id=wf_id,
                    object_key=f"visionflow/production/attempts/{job_id}/2/{sha_v2}.mp4",
                    media_kind="final_export",
                    content_type="video/mp4",
                    byte_size=8192,
                    checksum_sha256=sha_v2,
                    metadata_json={"render_job_id": str(job_id), "review_revision": 2, "quality_report_id": "qc-v2"},
                )
            )
            db.commit()

        with pytest.raises(WorkflowStateConflict):
            request_production_publication(run.id, conn_id, expected_revision=1, expected_artifact_sha256=sha_v1)

        # Case B: editing/invalidating timeline bumps revision to r2 and revokes PublishApproval & receipt
        with edit_run(run.id, invalidate=True):
            pass

        with Session(engine) as db:
            approval = db.scalar(select(PublishApproval).where(PublishApproval.workflow_run_id == wf_id))
            step = db.scalar(
                select(WorkflowStep).where(
                    WorkflowStep.workflow_run_id == wf_id,
                    WorkflowStep.step_key == "production_approval",
                )
            )
            assert approval is not None and approval.decision == "revoked"
            assert step is not None and step.state == "revoked"

        with pytest.raises(WorkflowStateConflict):
            request_production_publication(run.id, conn_id, expected_revision=1, expected_artifact_sha256=sha_v1)


def test_studio_workflow_approval_binds_mp4_checksum_and_revokes_on_rerender(isolated_pg):
    engine, _ = isolated_pg
    sha_v1 = "c" * 64
    sha_v2 = "d" * 64
    org_id = uuid.uuid4()
    wf_id = uuid.uuid4()
    conn_id = uuid.uuid4()

    with Session(engine) as session:
        session.add(Organization(id=org_id, slug=f"studio-{org_id.hex[:8]}", name="Studio Org"))
        session.flush()
        project = VideoProject(organization_id=org_id, title="Studio Short", brief="Studio approval checksum test")
        session.add(project)
        session.flush()
        session.add(
            WorkflowRun(
                id=wf_id,
                project_id=project.id,
                state=WorkflowState.APPROVAL_PENDING.value,
                idempotency_key=f"studio-{wf_id.hex}",
            )
        )
        session.flush()
        session.add(
            MediaAsset(
                organization_id=org_id,
                workflow_run_id=wf_id,
                object_key=f"visionflow/{wf_id}/exports/final-v1.mp4",
                media_kind="final_export",
                content_type="video/mp4",
                byte_size=2048,
                checksum_sha256=sha_v1,
                metadata_json={"review_revision": 2},
            )
        )
        session.add(
            PublisherConnection(
                id=conn_id,
                organization_id=org_id,
                provider="youtube",
                provider_account_id="UC_STUDIO",
                display_name="Studio Channel",
                encrypted_refresh_token="enc",
                scopes={"scope": "youtube.upload"},
                status="active",
                connected_by_subject="oidc|studio-op",
            )
        )
        session.commit()

    with Session(engine) as session:
        workflow = AdvanceWorkflow(SqlAlchemyWorkflowProgressionRepository(session))
        # Stale checksum or revision must be rejected
        with pytest.raises(WorkflowStateConflict, match="STALE_APPROVAL"):
            ManualApproval(workflow).approve(
                ApproveManualReviewCommand(
                    organization_id=org_id,
                    workflow_run_id=wf_id,
                    reviewer_subject="oidc|reviewer-studio",
                    note="Approve v1",
                    expected_revision=2,
                    expected_artifact_sha256=sha_v2,
                )
            )
        with pytest.raises(WorkflowStateConflict, match="STALE_APPROVAL"):
            ManualApproval(workflow).approve(
                ApproveManualReviewCommand(
                    organization_id=org_id,
                    workflow_run_id=wf_id,
                    reviewer_subject="oidc|reviewer-studio",
                    note="Approve v1",
                    expected_revision=1,
                    expected_artifact_sha256=sha_v1,
                )
            )
        assert session.scalar(select(func.count()).select_from(PublishApproval)) == 0

        # Matching revision + checksum succeeds
        ManualApproval(workflow).approve(
            ApproveManualReviewCommand(
                organization_id=org_id,
                workflow_run_id=wf_id,
                reviewer_subject="oidc|reviewer-studio",
                note="Approve v1",
                expected_revision=2,
                expected_artifact_sha256=sha_v1,
            )
        )

        # Simulate MP4 checksum changing in place after approval
        asset = session.scalar(select(MediaAsset).where(MediaAsset.workflow_run_id == wf_id))
        asset.checksum_sha256 = sha_v2
        session.commit()

        # Publishing the mutated MP4 under the old approval MUST fail
        with pytest.raises(WorkflowStateConflict, match="STALE_APPROVAL"):
            BeginManualPublish(workflow).execute(
                BeginManualPublishCommand(
                    organization_id=org_id,
                    workflow_run_id=wf_id,
                    publisher_connection_id=conn_id,
                    publisher_provider="youtube",
                    publisher_account_id="UC_STUDIO",
                    requested_by_subject="oidc|studio-op",
                )
            )
        assert session.scalar(select(func.count()).select_from(PublicationAttempt)) == 0


def test_studio_revoked_approval_cannot_be_auto_resurrected_on_publish(isolated_pg):
    engine, _ = isolated_pg
    sha_v1 = "e" * 64
    org_id = uuid.uuid4()
    wf_id = uuid.uuid4()
    conn_id = uuid.uuid4()

    with Session(engine) as session:
        session.add(Organization(id=org_id, slug=f"revoke-{org_id.hex[:8]}", name="Revoke Org"))
        session.flush()
        project = VideoProject(organization_id=org_id, title="Revoke Short", brief="Revoke test")
        session.add(project)
        session.flush()
        session.add(
            WorkflowRun(
                id=wf_id,
                project_id=project.id,
                state=WorkflowState.APPROVAL_PENDING.value,
                idempotency_key=f"revoke-{wf_id.hex}",
            )
        )
        session.flush()
        session.add(
            MediaAsset(
                organization_id=org_id,
                workflow_run_id=wf_id,
                object_key=f"visionflow/{wf_id}/exports/final.mp4",
                media_kind="final_export",
                content_type="video/mp4",
                byte_size=4096,
                checksum_sha256=sha_v1,
                metadata_json={"review_revision": 1},
            )
        )
        session.add(
            PublisherConnection(
                id=conn_id,
                organization_id=org_id,
                provider="youtube",
                provider_account_id="UC_REVOKE",
                display_name="Revoke Channel",
                encrypted_refresh_token="enc",
                scopes={"scope": "youtube.upload"},
                status="active",
                connected_by_subject="oidc|revoke-op",
            )
        )
        session.commit()

    with Session(engine) as session:
        workflow = AdvanceWorkflow(SqlAlchemyWorkflowProgressionRepository(session))
        ManualApproval(workflow).approve(
            ApproveManualReviewCommand(
                organization_id=org_id,
                workflow_run_id=wf_id,
                reviewer_subject="oidc|reviewer-revoke",
                note="Approved v1",
                expected_revision=1,
                expected_artifact_sha256=sha_v1,
            )
        )
        approval = session.scalar(select(PublishApproval).where(PublishApproval.workflow_run_id == wf_id))
        assert approval is not None
        approval.decision = "revoked"
        session.commit()

        # Even if WorkflowRun.state is still APPROVED, a revoked PublishApproval must NOT auto-create system_auto_publish.
        with pytest.raises(WorkflowStateConflict, match="STALE_APPROVAL"):
            BeginManualPublish(workflow).execute(
                BeginManualPublishCommand(
                    organization_id=org_id,
                    workflow_run_id=wf_id,
                    publisher_connection_id=conn_id,
                    publisher_provider="youtube",
                    publisher_account_id="UC_REVOKE",
                    requested_by_subject="oidc|revoke-op",
                )
            )
        session.rollback()
        approved_count = session.scalar(
            select(func.count()).select_from(PublishApproval).where(
                PublishApproval.workflow_run_id == wf_id,
                PublishApproval.decision == "approved",
            )
        )
        assert approved_count == 0
        assert session.scalar(select(func.count()).select_from(PublicationAttempt)) == 0


def test_studio_http_approval_and_manual_publish_enforce_binding_and_tenant_scope(isolated_pg):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.core.oidc import VerifiedIdentity
    from app.infrastructure.database import get_session
    from app.routers.auth import require_identity
    from app.routers.workflows import router as workflows_router

    engine, _ = isolated_pg
    sha_v1 = "5" * 64
    sha_wrong = "6" * 64
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    wf_a = uuid.uuid4()
    conn_a = uuid.uuid4()
    conn_b = uuid.uuid4()

    with Session(engine) as session:
        session.add_all([
            Organization(id=org_a, slug=f"orga-{org_a.hex[:8]}", name="Org A"),
            Organization(id=org_b, slug=f"orgb-{org_b.hex[:8]}", name="Org B"),
        ])
        session.flush()
        user_a = User(identity_subject="oidc|admin-a", email="a@example.com", display_name="Admin A")
        user_b = User(identity_subject="oidc|admin-b", email="b@example.com", display_name="Admin B")
        session.add_all([user_a, user_b])
        session.flush()
        session.add_all([
            OrganizationMembership(organization_id=org_a, user_id=user_a.id, role="administrator"),
            OrganizationMembership(organization_id=org_b, user_id=user_b.id, role="administrator"),
        ])
        project_a = VideoProject(organization_id=org_a, title="Org A Video", brief="Tenant isolation")
        session.add(project_a)
        session.flush()
        session.add(
            WorkflowRun(
                id=wf_a,
                project_id=project_a.id,
                state=WorkflowState.APPROVAL_PENDING.value,
                idempotency_key=f"http-{wf_a.hex}",
                prompt_manifest={"original": True},
            )
        )
        session.flush()
        session.add(
            MediaAsset(
                organization_id=org_a,
                workflow_run_id=wf_a,
                object_key=f"visionflow/{wf_a}/exports/final.mp4",
                media_kind="final_export",
                content_type="video/mp4",
                byte_size=4096,
                checksum_sha256=sha_v1,
                metadata_json={"review_revision": 3},
            )
        )
        session.add_all([
            PublisherConnection(
                id=conn_a,
                organization_id=org_a,
                provider="youtube",
                provider_account_id="UC_A",
                display_name="Channel A",
                encrypted_refresh_token="enc-a",
                scopes={"scope": "youtube.upload"},
                status="active",
                connected_by_subject="oidc|admin-a",
            ),
            PublisherConnection(
                id=conn_b,
                organization_id=org_b,
                provider="youtube",
                provider_account_id="UC_B",
                display_name="Channel B",
                encrypted_refresh_token="enc-b",
                scopes={"scope": "youtube.upload"},
                status="active",
                connected_by_subject="oidc|admin-b",
            ),
        ])
        session.commit()

    active_identity = {"value": VerifiedIdentity("oidc|admin-a", "a@example.com", "Admin A")}
    app = FastAPI()
    app.include_router(workflows_router)

    def _override_session():
        with Session(engine) as s:
            yield s

    app.dependency_overrides[get_session] = _override_session
    app.dependency_overrides[require_identity] = lambda: active_identity["value"]

    client = TestClient(app)

    # 1. Unapproved APPROVAL_PENDING workflow MUST NOT auto-approve via manual-dispatch
    unapproved = client.post(
        f"/workflows/{wf_a}/publication/manual-dispatch",
        json={"organization_id": str(org_a), "publisher_connection_id": str(conn_a)},
    )
    assert unapproved.status_code == 409, unapproved.text

    # 2. Cross-tenant caller (Org B admin) MUST NOT reach or mutate Org A's workflow
    active_identity["value"] = VerifiedIdentity("oidc|admin-b", "b@example.com", "Admin B")
    cross_tenant = client.post(
        f"/workflows/{wf_a}/publication/manual-dispatch",
        json={
            "organization_id": str(org_b),
            "publisher_connection_id": str(conn_b),
            "publish_metadata": {"youtube": {"title": "Hijacked"}},
        },
    )
    assert cross_tenant.status_code == 404, cross_tenant.text
    with Session(engine) as db:
        wf_row = db.get(WorkflowRun, wf_a)
        assert wf_row is not None
        assert wf_row.prompt_manifest == {"original": True}

    # 3. Approve endpoint enforces checksum/revision binding and idempotency
    active_identity["value"] = VerifiedIdentity("oidc|admin-a", "a@example.com", "Admin A")
    stale_approve = client.post(
        f"/workflows/{wf_a}/approval/approve",
        json={
            "organization_id": str(org_a),
            "note": "Wrong checksum",
            "expected_revision": 3,
            "expected_artifact_sha256": sha_wrong,
        },
    )
    assert stale_approve.status_code == 409, stale_approve.text
    assert "STALE_APPROVAL" in stale_approve.text

    ok_approve = client.post(
        f"/workflows/{wf_a}/approval/approve",
        json={
            "organization_id": str(org_a),
            "note": "Exact checksum",
            "expected_revision": 3,
            "expected_artifact_sha256": sha_v1,
        },
    )
    assert ok_approve.status_code == 200, ok_approve.text
    assert ok_approve.json()["state"] == "APPROVED"
    assert ok_approve.json()["changed"] is True

    replay_approve = client.post(
        f"/workflows/{wf_a}/approval/approve",
        json={
            "organization_id": str(org_a),
            "note": "Exact checksum",
            "expected_revision": 3,
            "expected_artifact_sha256": sha_v1,
        },
    )
    assert replay_approve.status_code == 200, replay_approve.text
    assert replay_approve.json()["changed"] is False

    stale_replay = client.post(
        f"/workflows/{wf_a}/approval/approve",
        json={
            "organization_id": str(org_a),
            "note": "Wrong checksum after approved",
            "expected_revision": 3,
            "expected_artifact_sha256": sha_wrong,
        },
    )
    assert stale_replay.status_code == 409, stale_replay.text
    assert "STALE_APPROVAL" in stale_replay.text

    # 4. manual-dispatch rejects stale expected_artifact_sha256 even when APPROVED
    stale_publish = client.post(
        f"/workflows/{wf_a}/publication/manual-dispatch",
        json={
            "organization_id": str(org_a),
            "publisher_connection_id": str(conn_a),
            "expected_revision": 3,
            "expected_artifact_sha256": sha_wrong,
        },
    )
    assert stale_publish.status_code == 409, stale_publish.text
    assert "STALE_PUBLISH" in stale_publish.text
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(PublicationAttempt)) == 0


def test_http_multi_publish_retry_and_manifest_enforce_approval_binding_pg(isolated_pg) -> None:
    """Verify multi-publish, failed-publish retry, and YouTube manifest enforce UX-06 binding in PG."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.core.oidc import VerifiedIdentity
    from app.infrastructure.database import get_session
    from app.infrastructure.overlay_uploads import OverlayUploadVerificationError
    from app.routers.auth import require_identity
    from app.routers.integrations import _issue_youtube_manifest, router as integrations_router
    from app.routers.workflows import router as workflows_router

    engine, _ = isolated_pg
    org_a, org_b = uuid.uuid4(), uuid.uuid4()
    wf_a, wf_unapproved, wf_retry = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    conn_a, conn_b = uuid.uuid4(), uuid.uuid4()
    sha_v1 = hashlib.sha256(b"multi-publish-v1").hexdigest()
    sha_v2 = hashlib.sha256(b"multi-publish-v2").hexdigest()

    with Session(engine) as session:
        session.add_all([
            Organization(id=org_a, slug=f"mp-a-{org_a.hex[:8]}", name="Multi Org A"),
            Organization(id=org_b, slug=f"mp-b-{org_b.hex[:8]}", name="Multi Org B"),
        ])
        session.flush()
        user_a = User(identity_subject="oidc|mp-admin-a", email="mpa@example.com", display_name="MP Admin A")
        user_b = User(identity_subject="oidc|mp-admin-b", email="mpb@example.com", display_name="MP Admin B")
        session.add_all([user_a, user_b])
        session.flush()
        session.add_all([
            OrganizationMembership(organization_id=org_a, user_id=user_a.id, role="administrator"),
            OrganizationMembership(organization_id=org_b, user_id=user_b.id, role="administrator"),
        ])
        proj_a = VideoProject(organization_id=org_a, title="Multi Pub Video", brief="Approval gate")
        session.add(proj_a)
        session.flush()
        session.add_all([
            WorkflowRun(id=wf_unapproved, project_id=proj_a.id, state=WorkflowState.APPROVAL_PENDING.value, idempotency_key=f"mp-u-{wf_unapproved.hex}"),
            WorkflowRun(id=wf_a, project_id=proj_a.id, state=WorkflowState.APPROVAL_PENDING.value, idempotency_key=f"mp-a-{wf_a.hex}", prompt_manifest={}),
            WorkflowRun(id=wf_retry, project_id=proj_a.id, state=WorkflowState.APPROVAL_PENDING.value, idempotency_key=f"mp-r-{wf_retry.hex}", prompt_manifest={}),
        ])
        session.flush()
        asset_retry = MediaAsset(
            organization_id=org_a,
            workflow_run_id=wf_retry,
            object_key=f"visionflow/{wf_retry}/exports/v1.mp4",
            media_kind="final_export",
            content_type="video/mp4",
            byte_size=4096,
            checksum_sha256=sha_v1,
            metadata_json={"review_revision": 1},
        )
        asset_a = MediaAsset(
            organization_id=org_a,
            workflow_run_id=wf_a,
            object_key=f"visionflow/{wf_a}/exports/v1.mp4",
            media_kind="final_export",
            content_type="video/mp4",
            byte_size=4096,
            checksum_sha256=sha_v1,
            metadata_json={"review_revision": 2},
        )
        session.add_all([asset_a, asset_retry])
        session.add_all([
            PublisherConnection(
                id=conn_a, organization_id=org_a, provider="youtube", provider_account_id="UC_MP_A",
                display_name="MP Channel A", encrypted_refresh_token="enc-a", scopes={"scope": "youtube.upload"},
                status="active", connected_by_subject="oidc|mp-admin-a",
            ),
            PublisherConnection(
                id=conn_b, organization_id=org_b, provider="youtube", provider_account_id="UC_MP_B",
                display_name="MP Channel B", encrypted_refresh_token="enc-b", scopes={"scope": "youtube.upload"},
                status="active", connected_by_subject="oidc|mp-admin-b",
            ),
        ])
        session.commit()

    active_identity = {"value": VerifiedIdentity("oidc|mp-admin-a", "mpa@example.com", "MP Admin A")}
    app = FastAPI()
    app.include_router(workflows_router)
    app.include_router(integrations_router)

    def _override_session():
        with Session(engine) as s:
            yield s

    app.dependency_overrides[get_session] = _override_session
    app.dependency_overrides[require_identity] = lambda: active_identity["value"]
    client = TestClient(app)

    # 1. /integrations/multi-publish MUST reject unapproved workflow with 409
    unapproved = client.post(
        "/integrations/multi-publish",
        json={
            "organization_id": str(org_a),
            "workflow_run_id": str(wf_unapproved),
            "targets": [{"publisher_connection_id": str(conn_a), "platform": "youtube", "title": "Bypass"}],
        },
    )
    assert unapproved.status_code == 409, unapproved.text

    # 2. Approve wf_a at revision 2 / sha_v1, then verify cross-tenant fails (404) & stale checksum fails (409)
    ok_app = client.post(
        f"/workflows/{wf_a}/approval/approve",
        json={"organization_id": str(org_a), "expected_revision": 2, "expected_artifact_sha256": sha_v1, "note": "Verified"},
    )
    assert ok_app.status_code == 200, ok_app.text

    active_identity["value"] = VerifiedIdentity("oidc|mp-admin-b", "mpb@example.com", "MP Admin B")
    cross = client.post(
        "/integrations/multi-publish",
        json={
            "organization_id": str(org_b),
            "workflow_run_id": str(wf_a),
            "targets": [{"publisher_connection_id": str(conn_b), "platform": "youtube", "title": "Hijack"}],
        },
    )
    assert cross.status_code == 404, cross.text

    active_identity["value"] = VerifiedIdentity("oidc|mp-admin-a", "mpa@example.com", "MP Admin A")
    stale_mp = client.post(
        "/integrations/multi-publish",
        json={
            "organization_id": str(org_a),
            "workflow_run_id": str(wf_a),
            "expected_revision": 2,
            "expected_artifact_sha256": sha_v2,
            "targets": [{"publisher_connection_id": str(conn_a), "platform": "youtube", "title": "Stale"}],
        },
    )
    assert stale_mp.status_code == 409, stale_mp.text
    assert "STALE_PUBLISH" in stale_mp.text
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(PublicationAttempt)) == 0

    # 3. Valid /integrations/multi-publish uses canonical BeginManualPublish -> PUBLISHING + 1 PublicationAttempt + no fake URL
    ok_mp = client.post(
        "/integrations/multi-publish",
        json={
            "organization_id": str(org_a),
            "workflow_run_id": str(wf_a),
            "expected_revision": 2,
            "expected_artifact_sha256": sha_v1,
            "targets": [{"publisher_connection_id": str(conn_a), "platform": "youtube", "title": "Bound Title"}],
        },
    )
    assert ok_mp.status_code == 200, ok_mp.text
    body = ok_mp.json()
    assert len(body["results"]) == 1
    assert body["results"][0]["status"] == "publishing"
    assert body["results"][0]["external_url"] is None
    with Session(engine) as db:
        wf_row = db.get(WorkflowRun, wf_a)
        assert wf_row is not None and wf_row.state == WorkflowState.PUBLISHING.value
        assert db.scalar(select(func.count()).select_from(PublicationAttempt).where(PublicationAttempt.workflow_run_id == wf_a)) == 1
        assert db.scalar(select(func.count()).select_from(OutboxEvent).where(OutboxEvent.aggregate_type == "publication_attempt")) == 1

    # 4. Simulate newer MediaAsset superseding wf_a export -> _issue_youtube_manifest MUST reject
    with Session(engine) as db:
        db.add(
            MediaAsset(
                organization_id=org_a,
                workflow_run_id=wf_a,
                object_key=f"visionflow/{wf_a}/exports/v2.mp4",
                media_kind="final_export",
                content_type="video/mp4",
                byte_size=4096,
                checksum_sha256=sha_v2,
                metadata_json={"review_revision": 3},
            )
        )
        db.commit()
        wf_obj = db.get(WorkflowRun, wf_a)
        with pytest.raises(OverlayUploadVerificationError):
            _issue_youtube_manifest(db, wf_obj, org_a, conn_a)

    # 5. Retry endpoint (/publication-attempts) blocks stale/revoked retry when export changes after YouTube failure
    ok_retry_app = client.post(
        f"/workflows/{wf_retry}/approval/approve",
        json={"organization_id": str(org_a), "expected_revision": 1, "expected_artifact_sha256": sha_v1, "note": "Approved v1"},
    )
    assert ok_retry_app.status_code == 200, ok_retry_app.text
    with Session(engine) as db:
        wf_r = db.get(WorkflowRun, wf_retry)
        assert wf_r is not None
        wf_r.state = WorkflowState.FAILED.value
        db.add(
            WorkflowStep(
                workflow_run_id=wf_retry,
                step_key="failure",
                state="failed",
                output_payload={"provider": "youtube", "failure_code": "UPLOAD_FAILED"},
            )
        )
        db.add(
            MediaAsset(
                organization_id=org_a,
                workflow_run_id=wf_retry,
                object_key=f"visionflow/{wf_retry}/exports/v2.mp4",
                media_kind="final_export",
                content_type="video/mp4",
                byte_size=5000,
                checksum_sha256=sha_v2,
                metadata_json={"review_revision": 2},
            )
        )
        db.commit()

    stale_retry = client.post(
        f"/workflows/{wf_retry}/publication-attempts",
        json={
            "organization_id": str(org_a),
            "publisher_connection_id": str(conn_a),
            "expected_revision": 1,
            "expected_artifact_sha256": sha_v1,
        },
    )
    assert stale_retry.status_code == 409, stale_retry.text
    assert "STALE" in stale_retry.text
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(PublicationAttempt).where(PublicationAttempt.workflow_run_id == wf_retry)) == 0
