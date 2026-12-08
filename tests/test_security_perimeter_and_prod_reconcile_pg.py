"""Isolated PostgreSQL & perimeter tests for Đợt 4m security hardening and Production YouTube reconciliation split."""
from __future__ import annotations

import asyncio
import hashlib
import io
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic import command as alembic_command
from alembic.config import Config
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

BACKEND_ROOT = Path(__file__).resolve().parents[1]
CONTROL_PLANE_ROOT = BACKEND_ROOT / "services" / "control-plane"
for path in (str(BACKEND_ROOT), str(CONTROL_PLANE_ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

from app.application.youtube_publication_verification import YOUTUBE_PROCESSING_FAILED
from app.application.youtube_upload_session import UPLOAD_SESSION_EXPIRED, UPLOAD_SESSION_STEP
from app.core.config import ConfigurationError
from app.core.oidc import VerifiedIdentity
from app.core.publisher_oauth_state import issue_state, verify_state
from app.core.publisher_token_cipher import PublisherTokenCipher
from app.core.tiktok_publisher import TikTokPublisherSettings
from app.domain.workflow import WorkflowState
from app.infrastructure.database import get_session
from app.infrastructure.models import (
    MediaAsset,
    Organization,
    OrganizationMembership,
    PublishApproval,
    PublicationAttempt,
    PublisherConnection,
    User,
    VideoProject,
    WorkflowRun,
    WorkflowStep,
)
from app.main import build_cors_config
from app.routers import integrations as integrations_router
from app.routers.auth import require_identity
from app.routers.workflows import router as workflows_router


@pytest.fixture
def isolated_pg(monkeypatch):
    raw_url = os.getenv("VISIONFLOW_TEST_POSTGRES_URL")
    if not raw_url:
        pytest.skip("VISIONFLOW_TEST_POSTGRES_URL is required for PostgreSQL perimeter & reconcile tests")
    if not any(host in raw_url for host in ("127.0.0.1", "localhost")):
        pytest.fail("VISIONFLOW_TEST_POSTGRES_URL must target localhost for isolated test schemas")

    schema = f"vf_sec_{uuid.uuid4().hex}"
    admin = create_engine(raw_url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    admin.dispose()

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
        yield engine
    finally:
        engine.dispose()
        drop = create_engine(raw_url)
        with drop.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        drop.dispose()


def _make_app(engine):
    active_identity: dict[str, VerifiedIdentity] = {
        "value": VerifiedIdentity("oidc|sec-admin", "sec@example.com", "Security Admin")
    }
    app = FastAPI()
    app.include_router(workflows_router, prefix="/api/v1")
    app.include_router(integrations_router.router, prefix="/api/v1")

    def _override_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_session] = _override_session
    app.dependency_overrides[require_identity] = lambda: active_identity["value"]
    return app


def test_cors_policy_rejects_vercel_wildcard_and_allows_exact_origins(monkeypatch) -> None:
    monkeypatch.setenv("VISIONFLOW_WEB_ORIGINS", "https://vision-flow-console.vercel.app")
    cfg = build_cors_config()
    assert cfg["allow_origin_regex"] is None
    assert "https://vision-flow-console.vercel.app" in cfg["allow_origins"]
    assert all("*" not in origin for origin in cfg["allow_origins"])
    assert "*" not in cfg["allow_methods"]
    assert "*" not in cfg["allow_headers"]

    cors_app = FastAPI()
    cors_app.add_middleware(CORSMiddleware, **cfg)

    @cors_app.get("/ping")
    def _ping() -> dict[str, bool]:
        return {"ok": True}

    client = TestClient(cors_app)
    evil = client.get("/ping", headers={"Origin": "https://evil-tenant.vercel.app"})
    assert evil.status_code == 200
    assert "access-control-allow-origin" not in evil.headers

    good = client.get("/ping", headers={"Origin": "https://vision-flow-console.vercel.app"})
    assert good.status_code == 200
    assert good.headers.get("access-control-allow-origin") == "https://vision-flow-console.vercel.app"


def test_publisher_token_cipher_tiktok_settings_and_oauth_state_fail_closed(monkeypatch) -> None:
    monkeypatch.delenv("VISIONFLOW_PUBLISHER_TOKEN_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("APP_SECRET_ENCRYPTION_KEY", raising=False)
    with pytest.raises(ConfigurationError):
        PublisherTokenCipher.from_env()

    cipher = PublisherTokenCipher(Fernet(Fernet.generate_key()))
    with pytest.raises(ValueError):
        cipher.decrypt("1//" + "plaintext_refresh")
    with pytest.raises(ValueError):
        cipher.decrypt("ya29." + "plaintext_access")

    for var in ("TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET", "TIKTOK_REDIRECT_URI", "TIKTOK_OAUTH_STATE_KEY"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(ConfigurationError):
        TikTokPublisherSettings.from_env()

    monkeypatch.setenv("TIKTOK_CLIENT_KEY", "tk-key")
    monkeypatch.setenv("TIKTOK_CLIENT_SECRET", "tk-secret")
    monkeypatch.setenv("TIKTOK_REDIRECT_URI", "http://localhost:8000/api/v1/integrations/tiktok/oauth/callback")
    monkeypatch.setenv("TIKTOK_OAUTH_STATE_KEY", "a" * 44)
    with pytest.raises(ConfigurationError, match="HTTPS"):
        TikTokPublisherSettings.from_env()

    monkeypatch.setenv("TIKTOK_REDIRECT_URI", "https://api.example/api/v1/integrations/tiktok/oauth/callback")
    monkeypatch.setenv("YOUTUBE_CLIENT_ID", "yt-cid")
    monkeypatch.setenv("YOUTUBE_CLIENT_SECRET", "yt-csec")
    monkeypatch.setenv("YOUTUBE_REDIRECT_URI", "https://api.example/api/v1/integrations/youtube/oauth/callback")
    monkeypatch.setenv("YOUTUBE_OAUTH_STATE_KEY", "eW91dHViZS1zdGF0ZS1rZXktMzItYnl0ZXMtdGVzdCEx")
    monkeypatch.setenv("TIKTOK_OAUTH_STATE_KEY", "dGlrdG9rLXN0YXRlLWtleS0zMi1ieXRlcy10ZXN0MSE=")
    org_id = uuid.uuid4()
    yt_state, _digest, _exp = issue_state(org_id, "oidc|operator", provider="youtube")
    payload = verify_state(yt_state, provider="youtube")
    assert payload["o"] == str(org_id)
    assert payload["s"] == "oidc|operator"
    assert payload["p"] == "youtube"
    with pytest.raises(ValueError):
        verify_state(yt_state, provider="tiktok")


def test_oauth_callback_sanitizes_errors_and_requires_console_origin(monkeypatch) -> None:
    class _DummySession:
        def rollback(self) -> None:
            pass

    app = FastAPI()
    app.include_router(integrations_router.router, prefix="/api/v1")

    def _override_dummy_session():
        yield _DummySession()

    app.dependency_overrides[get_session] = _override_dummy_session
    client = TestClient(app)

    for var in (
        "VISIONFLOW_WEB_ORIGINS",
        "YOUTUBE_CLIENT_ID",
        "YOUTUBE_CLIENT_SECRET",
        "YOUTUBE_REDIRECT_URI",
        "YOUTUBE_OAUTH_STATE_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    with pytest.raises(ConfigurationError):
        integrations_router._console_callback_url("youtube_oauth=connected")

    monkeypatch.setenv("VISIONFLOW_WEB_ORIGINS", "http://vision-flow-console.vercel.app")
    with pytest.raises(ConfigurationError):
        integrations_router._console_callback_url("youtube_oauth=connected")

    monkeypatch.setenv("YOUTUBE_CLIENT_ID", "yt-cid")
    monkeypatch.setenv("YOUTUBE_CLIENT_SECRET", "yt-csec")
    monkeypatch.setenv("YOUTUBE_REDIRECT_URI", "https://api.example/api/v1/integrations/youtube/oauth/callback")
    monkeypatch.setenv("YOUTUBE_OAUTH_STATE_KEY", "eW91dHViZS1zdGF0ZS1rZXktMzItYnl0ZXMtdGVzdCEx")
    monkeypatch.setenv("VISIONFLOW_WEB_ORIGINS", "https://vision-flow-console.vercel.app")

    assert (
        integrations_router._console_callback_url("youtube_oauth=connected")
        == "https://vision-flow-console.vercel.app/?youtube_oauth=connected"
    )

    bad_state = client.get("/api/v1/integrations/youtube/oauth/callback?code=abc&state=tampered")
    assert bad_state.status_code == 400
    detail = bad_state.json()["detail"]
    assert detail == "YouTube connection could not be completed"
    assert "tampered" not in detail


def test_production_upload_source_enforces_size_limit_and_cleans_up_partial_file(monkeypatch, tmp_path) -> None:
    from production import production_controller as pc

    monkeypatch.setattr(pc, "UPLOADS_DIR", tmp_path)
    monkeypatch.setenv("VISIONFLOW_MAX_SOURCE_UPLOAD_BYTES", "1024")

    oversized = UploadFile(filename="too_big.mp4", file=io.BytesIO(b"x" * 2048))
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(pc._handle_upload_source(oversized))
    assert exc_info.value.status_code == 413
    assert list(tmp_path.iterdir()) == []

    empty = UploadFile(filename="empty.mp4", file=io.BytesIO(b""))
    with pytest.raises(HTTPException) as empty_exc:
        asyncio.run(pc._handle_upload_source(empty))
    assert empty_exc.value.status_code == 422
    assert list(tmp_path.iterdir()) == []

    valid = UploadFile(filename="clip.mp4", file=io.BytesIO(b"ok" * 256))
    result = asyncio.run(pc._handle_upload_source(valid))
    assert result["provenance"] == "USER"
    saved_path = Path(result["file_ref"])
    assert saved_path.exists()
    assert saved_path.stat().st_size == 512


def test_production_reconcile_split_and_lifecycle_pg(isolated_pg, monkeypatch) -> None:
    engine = isolated_pg
    monkeypatch.setenv("VISIONFLOW_PUBLISHER_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))
    org_id = uuid.uuid4()
    conn_yt = uuid.uuid4()
    wf_nonprod, wf_expired, wf_processing = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    att_nonprod, att_expired, att_processing = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    asset_exp, asset_proc = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(timezone.utc)

    with Session(engine) as session:
        session.add(Organization(id=org_id, slug=f"sec-{org_id.hex[:8]}", name="Sec Perimeter Org"))
        user = User(identity_subject="oidc|sec-admin", email="sec@example.com", display_name="Security Admin")
        session.add(user)
        session.flush()
        session.add(OrganizationMembership(organization_id=org_id, user_id=user.id, role="administrator"))
        session.add(
            PublisherConnection(
                id=conn_yt,
                organization_id=org_id,
                provider="youtube",
                provider_account_id="UC_SEC_CHANNEL",
                display_name="Sec YouTube",
                encrypted_refresh_token=PublisherTokenCipher.from_env().encrypt("yt-refresh-token"),
                scopes={"granted": "youtube.upload"},
                status="active",
                connected_by_subject="oidc|sec-admin",
            )
        )

        p1 = VideoProject(organization_id=org_id, title="Legacy Uploading Run", brief="Non-prod")
        p2 = VideoProject(organization_id=org_id, title="Prod Expired Session Run", brief="Prod exp")
        p3 = VideoProject(organization_id=org_id, title="Prod Processing Failed Run", brief="Prod proc")
        session.add_all([p1, p2, p3])
        session.flush()

        session.add_all([
            WorkflowRun(
                id=wf_nonprod, project_id=p1.id, state=WorkflowState.PUBLISHING.value,
                idempotency_key=f"np-{wf_nonprod.hex}", input_payload={},
            ),
            WorkflowRun(
                id=wf_expired, project_id=p2.id, state=WorkflowState.PUBLISHING.value,
                idempotency_key=f"pe-{wf_expired.hex}", input_payload={"production_intake": True},
            ),
            WorkflowRun(
                id=wf_processing, project_id=p3.id, state=WorkflowState.PUBLISHING.value,
                idempotency_key=f"pp-{wf_processing.hex}", input_payload={"production_intake": True},
            ),
        ])
        session.flush()

        sha_exp = hashlib.sha256(b"exp-mp4").hexdigest()
        sha_proc = hashlib.sha256(b"proc-mp4").hexdigest()
        session.add_all([
            MediaAsset(
                id=asset_exp, organization_id=org_id, workflow_run_id=wf_expired,
                object_key=f"visionflow/{wf_expired}/final.mp4", media_kind="final_export",
                content_type="video/mp4", byte_size=2048, checksum_sha256=sha_exp,
                metadata_json={"review_revision": 1}, created_at=now,
            ),
            MediaAsset(
                id=asset_proc, organization_id=org_id, workflow_run_id=wf_processing,
                object_key=f"visionflow/{wf_processing}/final.mp4", media_kind="final_export",
                content_type="video/mp4", byte_size=4096, checksum_sha256=sha_proc,
                metadata_json={"review_revision": 2}, created_at=now,
            ),
        ])
        session.flush()

        session.add_all([
            PublishApproval(
                workflow_run_id=wf_expired, export_asset_id=asset_exp,
                reviewer_subject="oidc|sec-admin", decision="approved", note="Approved r1",
            ),
            PublishApproval(
                workflow_run_id=wf_processing, export_asset_id=asset_proc,
                reviewer_subject="oidc|sec-admin", decision="approved", note="Approved r2",
            ),
            PublicationAttempt(
                id=att_nonprod, workflow_run_id=wf_nonprod, publisher_connection_id=conn_yt,
                attempt_number=1, state="uploading", requested_by_subject="oidc|sec-admin",
            ),
            PublicationAttempt(
                id=att_expired, workflow_run_id=wf_expired, publisher_connection_id=conn_yt,
                attempt_number=1, state="uploading", requested_by_subject="oidc|sec-admin",
                failure_code=UPLOAD_SESSION_EXPIRED,
                external_video_id=None, lease_token=None,
            ),
            PublicationAttempt(
                id=att_processing, workflow_run_id=wf_processing, publisher_connection_id=conn_yt,
                attempt_number=1, state="uploading", requested_by_subject="oidc|sec-admin",
                failure_code=YOUTUBE_PROCESSING_FAILED,
                external_video_id="ytProcVid02", external_url="https://www.youtube.com/watch?v=ytProcVid02",
                lease_token=None,
            ),
            WorkflowStep(
                workflow_run_id=wf_expired,
                step_key="production_approval",
                state="approved",
                output_payload={
                    "artifact_id": str(asset_exp),
                    "organization_id": str(org_id),
                    "artifact_sha256": sha_exp,
                    "review_revision": 1,
                },
            ),
            WorkflowStep(
                workflow_run_id=wf_processing,
                step_key="production_approval",
                state="approved",
                output_payload={
                    "artifact_id": str(asset_proc),
                    "organization_id": str(org_id),
                    "artifact_sha256": sha_proc,
                    "review_revision": 2,
                },
            ),
            WorkflowStep(
                workflow_run_id=wf_expired,
                step_key=f"{UPLOAD_SESSION_STEP}:{att_expired}",
                state="expired",
                output_payload={"artifact_id": str(asset_exp), "checksum": sha_exp, "byte_size": 2048},
            ),
            WorkflowStep(
                workflow_run_id=wf_processing,
                step_key=f"{UPLOAD_SESSION_STEP}:{att_processing}",
                state="recorded",
                output_payload={"artifact_id": str(asset_proc), "checksum": sha_proc, "byte_size": 4096},
            ),
        ])
        session.commit()

    client = TestClient(_make_app(engine))

    history = client.get(f"/api/v1/organizations/{org_id}/publication-attempts")
    assert history.status_code == 200
    by_id = {item["id"]: item for item in history.json()["items"]}
    assert by_id[str(att_nonprod)]["is_production"] is False
    assert by_id[str(att_expired)]["is_production"] is True
    assert by_id[str(att_processing)]["is_production"] is True

    # Legacy manual reconcile must be rejected with 409 on Production runs.
    blocked = client.post(
        f"/api/v1/workflows/{wf_expired}/publication-attempts/{att_expired}/reconcile-published",
        json={
            "organization_id": str(org_id),
            "video_id": "ytExpired99",
            "video_url": "https://www.youtube.com/watch?v=ytExpired99",
        },
    )
    assert blocked.status_code == 409

    with patch.object(
        integrations_router,
        "_verify_production_video",
        return_value={
            "verified_channel_id": "UC_SEC_CHANNEL",
            "verified_processing_status": "succeeded",
            "verified_privacy_status": "unlisted",
        },
    ) as verify_mock:
        confirm_resp = client.post(
            f"/api/v1/integrations/youtube/publication-attempts/{att_expired}/confirm-expired",
            json={
                "organization_id": str(org_id),
                "video_id": "ytExpired99",
                "evidence_note": "Verified duration and frame match in YouTube Studio",
            },
        )
        assert confirm_resp.status_code == 200
        assert confirm_resp.json()["state"] == "succeeded"

        recheck_resp = client.post(
            f"/api/v1/integrations/youtube/publication-attempts/{att_processing}/recheck-processing",
            json={"organization_id": str(org_id)},
        )
        assert recheck_resp.status_code == 200
        assert recheck_resp.json()["state"] == "succeeded"
        assert verify_mock.call_count == 2
