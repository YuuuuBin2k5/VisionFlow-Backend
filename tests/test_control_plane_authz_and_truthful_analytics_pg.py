"""Isolated PostgreSQL regression suite for Đợt 4h Control Plane authorization, approval integrity, and truthful analytics."""
from __future__ import annotations

import hashlib
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic import command as alembic_command
from alembic.config import Config
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

BACKEND_ROOT = Path(__file__).resolve().parents[1]
CONTROL_PLANE_ROOT = BACKEND_ROOT / "services" / "control-plane"
for path in (str(BACKEND_ROOT), str(CONTROL_PLANE_ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

from app.application.advance_workflow import AdvanceWorkflow
from app.application.begin_manual_publish import BeginManualPublish, BeginManualPublishCommand
from app.application.manual_approval import ApproveManualReviewCommand, ManualApproval
from app.core.credential_cipher import ProviderCredentialCipher, secret_fingerprint
from app.core.oidc import VerifiedIdentity
from app.domain.workflow import WorkflowState
from app.infrastructure.database import get_session
from app.infrastructure.workflow_progression_repository import SqlAlchemyWorkflowProgressionRepository
from app.infrastructure.models import (
    ChannelLearningMetric,
    MediaAsset,
    Organization,
    OrganizationMembership,
    ProviderCredential,
    PublishApproval,
    PublisherConnection,
    User,
    VideoProject,
    WorkflowRun,
)
from app.routers.ai_video import router as ai_video_router
from app.routers.analytics import router as analytics_router
from app.routers.auth import require_identity
from app.routers.automation_batches import router as automation_batches_router
from app.routers.dubbing import router as dubbing_router
from app.routers.workflows import router as workflows_router


@pytest.fixture
def isolated_pg(monkeypatch):
    raw_url = os.getenv("VISIONFLOW_TEST_POSTGRES_URL")
    if not raw_url:
        pytest.skip("VISIONFLOW_TEST_POSTGRES_URL is required for PostgreSQL Đợt 4h integration tests")
    if not any(host in raw_url for host in ("127.0.0.1", "localhost")):
        pytest.fail("VISIONFLOW_TEST_POSTGRES_URL must target localhost for isolated test schemas")

    schema = f"vf_dot4h_{uuid.uuid4().hex}"
    admin_engine = create_engine(raw_url)
    with admin_engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    admin_engine.dispose()

    sep = "&" if "?" in raw_url else "?"
    scoped_url = f"{raw_url}{sep}options=-csearch_path={schema}"
    monkeypatch.setenv("VISIONFLOW_ALLOW_INSECURE_DB", "true")
    monkeypatch.setenv("DATABASE_URL", scoped_url)
    monkeypatch.setenv("MIGRATION_DATABASE_URL", scoped_url)

    cfg = Config(str(CONTROL_PLANE_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(CONTROL_PLANE_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", scoped_url)
    alembic_command.upgrade(cfg, "head")

    engine = create_engine(scoped_url, pool_pre_ping=True)
    try:
        yield engine, scoped_url
    finally:
        engine.dispose()
        drop_engine = create_engine(raw_url)
        with drop_engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        drop_engine.dispose()


def _seed_two_orgs(engine) -> dict[str, uuid.UUID]:
    org_a, org_b = uuid.uuid4(), uuid.uuid4()
    conn_a = uuid.uuid4()
    with Session(engine) as session:
        session.add_all([
            Organization(id=org_a, slug=f"h4a-{org_a.hex[:8]}", name="Org A"),
            Organization(id=org_b, slug=f"h4b-{org_b.hex[:8]}", name="Org B"),
        ])
        session.flush()
        admin_a = User(identity_subject="oidc|4h-admin-a", email="a4h@example.com", display_name="Admin A")
        viewer_a = User(identity_subject="oidc|4h-viewer-a", email="v4h@example.com", display_name="Viewer A")
        admin_b = User(identity_subject="oidc|4h-admin-b", email="b4h@example.com", display_name="Admin B")
        session.add_all([admin_a, viewer_a, admin_b])
        session.flush()
        session.add_all([
            OrganizationMembership(organization_id=org_a, user_id=admin_a.id, role="administrator"),
            OrganizationMembership(organization_id=org_a, user_id=viewer_a.id, role="viewer"),
            OrganizationMembership(organization_id=org_b, user_id=admin_b.id, role="administrator"),
            PublisherConnection(
                id=conn_a,
                organization_id=org_a,
                provider="youtube",
                provider_account_id="UC_4H_A",
                display_name="Org A YouTube",
                encrypted_refresh_token="enc-token",
                scopes={"scope": "youtube.upload"},
                status="active",
                connected_by_subject="oidc|4h-admin-a",
            ),
        ])
        session.commit()
    return {"org_a": org_a, "org_b": org_b, "conn_a": conn_a}


def _make_app(engine):
    active_identity: dict[str, VerifiedIdentity | None] = {
        "value": VerifiedIdentity("oidc|4h-admin-a", "a4h@example.com", "Admin A")
    }
    app = FastAPI()
    for router in (
        workflows_router,
        ai_video_router,
        analytics_router,
        automation_batches_router,
        dubbing_router,
    ):
        app.include_router(router)

    def _override_session():
        with Session(engine) as session:
            yield session

    def _override_identity():
        if active_identity["value"] is None:
            from fastapi import HTTPException
            raise HTTPException(status_code=401, detail="Bearer authentication is required")
        return active_identity["value"]

    app.dependency_overrides[get_session] = _override_session
    app.dependency_overrides[require_identity] = _override_identity
    return app, active_identity


def test_submit_dispatch_revert_and_failure_enforce_authz_and_approval_integrity(isolated_pg) -> None:
    engine, _ = isolated_pg
    ids = _seed_two_orgs(engine)
    org_a, org_b, conn_a = ids["org_a"], ids["org_b"], ids["conn_a"]

    wf_draft = uuid.uuid4()
    wf_failed_valid = uuid.uuid4()
    wf_failed_superseded = uuid.uuid4()
    wf_published = uuid.uuid4()
    wf_prod = uuid.uuid4()
    sha1 = hashlib.sha256(b"dot4h-v1").hexdigest()
    sha2 = hashlib.sha256(b"dot4h-v2").hexdigest()

    with Session(engine) as session:
        proj = VideoProject(organization_id=org_a, title="Đợt 4h Security", brief="Isolation & Approval")
        session.add(proj)
        session.flush()
        session.add_all([
            WorkflowRun(id=wf_draft, project_id=proj.id, state=WorkflowState.DRAFT.value, idempotency_key=f"d-{wf_draft.hex}", input_payload={}),
            WorkflowRun(id=wf_failed_valid, project_id=proj.id, state=WorkflowState.APPROVAL_PENDING.value, idempotency_key=f"fv-{wf_failed_valid.hex}", input_payload={}),
            WorkflowRun(id=wf_failed_superseded, project_id=proj.id, state=WorkflowState.APPROVAL_PENDING.value, idempotency_key=f"fs-{wf_failed_superseded.hex}", input_payload={}),
            WorkflowRun(id=wf_published, project_id=proj.id, state=WorkflowState.PUBLISHED.value, idempotency_key=f"p-{wf_published.hex}", input_payload={}),
            WorkflowRun(id=wf_prod, project_id=proj.id, state=WorkflowState.FAILED.value, idempotency_key=f"pr-{wf_prod.hex}", input_payload={"production_intake": True}),
        ])
        session.flush()
        asset_valid = MediaAsset(
            organization_id=org_a,
            workflow_run_id=wf_failed_valid,
            object_key=f"visionflow/{wf_failed_valid}/exports/v1.mp4",
            media_kind="final_export",
            content_type="video/mp4",
            byte_size=1024,
            checksum_sha256=sha1,
            metadata_json={"review_revision": 1},
        )
        asset_sup_1 = MediaAsset(
            organization_id=org_a,
            workflow_run_id=wf_failed_superseded,
            object_key=f"visionflow/{wf_failed_superseded}/exports/v1.mp4",
            media_kind="final_export",
            content_type="video/mp4",
            byte_size=1024,
            checksum_sha256=sha1,
            metadata_json={"review_revision": 1},
        )
        session.add_all([asset_valid, asset_sup_1])
        session.commit()

        adv = AdvanceWorkflow(SqlAlchemyWorkflowProgressionRepository(session))
        ManualApproval(adv).approve(
            ApproveManualReviewCommand(org_a, wf_failed_valid, "oidc|4h-admin-a", "Approved v1", "1" * 32, expected_revision=1, expected_artifact_sha256=sha1)
        )
        BeginManualPublish(adv).execute(
            BeginManualPublishCommand(org_a, wf_failed_valid, conn_a, "youtube", "UC_4H_A", "oidc|4h-admin-a", trace_id="2" * 32)
        )
        row_fv = session.get(WorkflowRun, wf_failed_valid)
        row_fv.state = WorkflowState.FAILED.value

        ManualApproval(adv).approve(
            ApproveManualReviewCommand(org_a, wf_failed_superseded, "oidc|4h-admin-a", "Approved v1", "3" * 32, expected_revision=1, expected_artifact_sha256=sha1)
        )
        BeginManualPublish(adv).execute(
            BeginManualPublishCommand(org_a, wf_failed_superseded, conn_a, "youtube", "UC_4H_A", "oidc|4h-admin-a", trace_id="4" * 32)
        )
        row_fs = session.get(WorkflowRun, wf_failed_superseded)
        row_fs.state = WorkflowState.FAILED.value
        session.add(
            MediaAsset(
                organization_id=org_a,
                workflow_run_id=wf_failed_superseded,
                object_key=f"visionflow/{wf_failed_superseded}/exports/v2.mp4",
                media_kind="final_export",
                content_type="video/mp4",
                byte_size=2048,
                checksum_sha256=sha2,
                metadata_json={"review_revision": 2},
                created_at=datetime.now(timezone.utc) + timedelta(seconds=10),
            )
        )
        session.commit()

    app, active_identity = _make_app(engine)
    client = TestClient(app)

    # 1. Cross-tenant Org B admin cannot submit or dispatch_render on Org A's workflow
    active_identity["value"] = VerifiedIdentity("oidc|4h-admin-b", "b4h@example.com", "Admin B")
    r_sub = client.post(f"/workflows/{wf_draft}/submit", json={"organization_id": str(org_a), "render_target": "MODAL"})
    assert r_sub.status_code == 403, r_sub.text
    r_disp = client.post(
        f"/workflows/{wf_draft}/dispatch-render",
        json={"organization_id": str(org_a), "render_target": "MODAL", "extra_payload": {"hijack": "yes"}},
    )
    assert r_disp.status_code == 403, r_disp.text
    with Session(engine) as db:
        draft_row = db.get(WorkflowRun, wf_draft)
        assert draft_row.state == WorkflowState.DRAFT.value
        assert draft_row.input_payload == {}

    # 2. revert-to-queue enforces PUBLISH_EXECUTE, tenant scope, state guard, and active un-superseded approval
    active_identity["value"] = VerifiedIdentity("oidc|4h-viewer-a", "v4h@example.com", "Viewer A")
    assert client.post(f"/workflows/{wf_failed_valid}/revert-to-queue", json={"organization_id": str(org_a)}).status_code == 403

    active_identity["value"] = VerifiedIdentity("oidc|4h-admin-b", "b4h@example.com", "Admin B")
    assert client.post(f"/workflows/{wf_failed_valid}/revert-to-queue", json={"organization_id": str(org_b)}).status_code == 404

    active_identity["value"] = VerifiedIdentity("oidc|4h-admin-a", "a4h@example.com", "Admin A")
    assert client.post(f"/workflows/{wf_draft}/revert-to-queue", json={"organization_id": str(org_a)}).status_code == 409
    assert client.post(f"/workflows/{wf_prod}/revert-to-queue", json={"organization_id": str(org_a)}).status_code == 409
    assert client.post(f"/workflows/{wf_failed_superseded}/revert-to-queue", json={"organization_id": str(org_a)}).status_code == 409

    ok_rev = client.post(f"/workflows/{wf_failed_valid}/revert-to-queue", json={"organization_id": str(org_a)})
    assert ok_rev.status_code == 200, ok_rev.text
    assert ok_rev.json()["state"] == "APPROVED"

    # 3. report_workflow_failure requires auth + WORKFLOW_ADVANCE + blocks terminal overwrite
    active_identity["value"] = None
    assert client.post(f"/workflows/{wf_draft}/failure", json={"organization_id": str(org_a), "error": "x"}).status_code == 401

    active_identity["value"] = VerifiedIdentity("oidc|4h-admin-b", "b4h@example.com", "Admin B")
    assert client.post(f"/workflows/{wf_draft}/failure", json={"organization_id": str(org_a), "error": "x"}).status_code == 403

    active_identity["value"] = VerifiedIdentity("oidc|4h-admin-a", "a4h@example.com", "Admin A")
    assert client.post(f"/workflows/{wf_published}/failure", json={"organization_id": str(org_a), "error": "overwrite"}).status_code == 409
    ok_fail = client.post(f"/workflows/{wf_draft}/failure", json={"organization_id": str(org_a), "error": "boom"})
    assert ok_fail.status_code == 200, ok_fail.text
    assert ok_fail.json()["state"] == "FAILED"


def test_ai_video_analytics_thumbnails_and_dubbing_enforce_tenant_scope_and_truthful_metrics(isolated_pg, monkeypatch) -> None:
    engine, _ = isolated_pg
    ids = _seed_two_orgs(engine)
    org_a, org_b = ids["org_a"], ids["org_b"]

    enc_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("VISIONFLOW_CREDENTIAL_ENCRYPTION_KEY", enc_key)
    cipher = ProviderCredentialCipher.from_env()
    secret_a = "fal-org-a-secret-key-123456"
    secret_b = "kling-org-b-secret-key-7890"

    with Session(engine) as session:
        session.add_all([
            ProviderCredential(
                organization_id=org_a,
                provider="fal",
                label="Org A Fal",
                secret_ciphertext=cipher.encrypt(secret_a),
                secret_fingerprint=secret_fingerprint(secret_a),
                priority=1,
                status="active",
                capabilities={},
                created_by_subject="oidc|4h-admin-a",
            ),
            ProviderCredential(
                organization_id=org_b,
                provider="kling",
                label="Org B Kling",
                secret_ciphertext=cipher.encrypt(secret_b),
                secret_fingerprint=secret_fingerprint(secret_b),
                priority=1,
                status="active",
                capabilities={},
                created_by_subject="oidc|4h-admin-b",
            ),
        ])
        session.commit()

    app, active_identity = _make_app(engine)
    client = TestClient(app)

    # 1. /ai-video/* rejects anonymous and cross-tenant callers, decrypts ONLY caller org's secret_ciphertext
    active_identity["value"] = None
    assert client.get(f"/ai-video/providers/health?organization_id={org_a}").status_code == 401
    assert client.post(f"/ai-video/render-scene?organization_id={org_a}", json={"prompt": "City sunset shot"}).status_code == 401

    active_identity["value"] = VerifiedIdentity("oidc|4h-admin-b", "b4h@example.com", "Admin B")
    assert client.get(f"/ai-video/providers/health?organization_id={org_a}").status_code == 403
    assert client.post(f"/ai-video/render-scene?organization_id={org_a}", json={"prompt": "City sunset shot"}).status_code == 403
    assert client.post(f"/ai-video/providers/reset?organization_id={org_a}", json={"provider_name": "fal"}).status_code == 403

    active_identity["value"] = VerifiedIdentity("oidc|4h-viewer-a", "v4h@example.com", "Viewer A")
    assert client.post(f"/ai-video/providers/reset?organization_id={org_a}", json={"provider_name": "fal"}).status_code == 403

    active_identity["value"] = VerifiedIdentity("oidc|4h-admin-a", "a4h@example.com", "Admin A")
    assert client.get(f"/ai-video/providers/health?organization_id={org_a}").status_code == 200
    captured_commands = []

    async def _fake_execute(self, cmd):
        captured_commands.append(cmd)
        from app.application.generate_ai_video_scene import GenerateSceneVideoResult
        return GenerateSceneVideoResult(
            video_url="https://example.invalid/mock.mp4",
            provider_used="fal",
            category_used="primary",
            fallback_occurred=False,
            fallback_history=[],
        )

    with patch("app.routers.ai_video.GenerateAIVideoScene.execute", new=_fake_execute):
        res_render = client.post(
            f"/ai-video/render-scene?organization_id={org_a}",
            json={"prompt": "Ocean waves in moonlight"},
        )
    assert res_render.status_code == 200, res_render.text
    assert len(captured_commands) == 1
    assert captured_commands[0].custom_api_keys == {"fal": secret_a}
    assert "kling" not in captured_commands[0].custom_api_keys

    # 2. /channel-insights: authz enforced + zero fabricated metrics when unmeasured + exact average when measured
    active_identity["value"] = None
    assert client.get(f"/organizations/{org_a}/channel-insights").status_code == 401
    active_identity["value"] = VerifiedIdentity("oidc|4h-admin-b", "b4h@example.com", "Admin B")
    assert client.get(f"/organizations/{org_a}/channel-insights").status_code == 403

    active_identity["value"] = VerifiedIdentity("oidc|4h-admin-a", "a4h@example.com", "Admin A")
    empty_insights = client.get(f"/organizations/{org_a}/channel-insights")
    assert empty_insights.status_code == 200, empty_insights.text
    empty_body = empty_insights.json()
    assert empty_body["data_status"] == "insufficient_data"
    assert empty_body["total_analyzed_videos"] == 0
    assert empty_body["avg_completion_rate"] is None
    assert empty_body["retention_gain_percent"] is None
    assert empty_body["recommended_peak_slots"] == []

    with Session(engine) as session:
        session.add_all([
            ChannelLearningMetric(
                organization_id=org_a,
                channel_handle="@TestChannel",
                completion_rate=0.60,
                ai_winning_formula={"recommended_genre": "science", "recommended_duration_sec": 45},
            ),
            ChannelLearningMetric(
                organization_id=org_a,
                channel_handle="@TestChannel",
                completion_rate=0.80,
                ai_winning_formula={"recommended_genre": "science", "recommended_duration_sec": 50},
            ),
        ])
        session.commit()

    measured = client.get(f"/organizations/{org_a}/channel-insights?channel_handle=@TestChannel")
    assert measured.status_code == 200, measured.text
    m_body = measured.json()
    assert m_body["data_status"] == "measured"
    assert m_body["total_analyzed_videos"] == 2
    assert m_body["avg_completion_rate"] == pytest.approx(0.7, abs=1e-4)
    assert m_body["recommended_genre"] == "science"
    assert m_body["retention_gain_percent"] is None

    # 3. generate-thumbnails rejects VIEWER; dubbing/status rejects unauthorized caller with 403 even on nonexistent UUID
    active_identity["value"] = VerifiedIdentity("oidc|4h-viewer-a", "v4h@example.com", "Viewer A")
    thumb_denied = client.post(
        f"/organizations/{org_a}/automation-batches/generate-thumbnails",
        json={"title": "Test Title"},
    )
    assert thumb_denied.status_code == 403, thumb_denied.text

    active_identity["value"] = VerifiedIdentity("oidc|4h-admin-b", "b4h@example.com", "Admin B")
    dub_probe = client.get(f"/dubbing/status/{uuid.uuid4()}?organization_id={org_a}")
    assert dub_probe.status_code == 403, dub_probe.text
