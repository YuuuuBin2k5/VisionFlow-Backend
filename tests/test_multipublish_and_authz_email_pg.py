"""Isolated PostgreSQL integration tests for multi-publish truthfulness, manifest logging fix, YouTube URL validation, and OIDC email authz parity."""
from __future__ import annotations

import ast
import hashlib
import logging
import os
import sys
import uuid
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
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

from app.core.oidc import VerifiedIdentity
from app.core.publisher_token_cipher import PublisherTokenCipher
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
from app.routers import (
    auth as auth_router,
    channel_production_schedules as schedules_router,
    creative_sessions as creative_sessions_router,
    credentials as credentials_router,
    integrations as integrations_router,
    prompts as prompts_router,
    workflows as workflows_router,
)
from app.services.tiktok_api_client import TikTokApiException


@pytest.fixture
def isolated_pg(monkeypatch):
    raw_url = os.getenv("VISIONFLOW_TEST_POSTGRES_URL")
    if not raw_url:
        pytest.skip("VISIONFLOW_TEST_POSTGRES_URL is required for PostgreSQL multi-publish tests")
    if not any(host in raw_url for host in ("127.0.0.1", "localhost")):
        pytest.fail("VISIONFLOW_TEST_POSTGRES_URL must target localhost for isolated test schemas")

    schema = f"vf_mpub_{uuid.uuid4().hex}"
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
        "value": VerifiedIdentity("oidc|mpub-admin", "mpub@example.com", "MultiPublish Admin", scopes=["publish:execute"])
    }
    app = FastAPI()
    for router in (
        integrations_router.router,
        workflows_router.router,
        creative_sessions_router.router,
        schedules_router.router,
        credentials_router.router,
        prompts_router.router,
    ):
        app.include_router(router, prefix="/api/v1")

    def _override_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_session] = _override_session
    app.dependency_overrides[auth_router.require_identity] = lambda: active_identity["value"]
    return app, active_identity


def _seed_approved_tiktok_workflow(engine) -> dict[str, Any]:
    org_id = uuid.uuid4()
    conn_tt = uuid.uuid4()
    conn_yt = uuid.uuid4()
    wf_id = uuid.uuid4()
    asset_id = uuid.uuid4()
    sha = hashlib.sha256(b"approved-mp4-4l").hexdigest()

    test_cipher_key = Fernet.generate_key().decode("ascii")
    cipher = PublisherTokenCipher(Fernet(test_cipher_key.encode("ascii")))

    with Session(engine) as session:
        session.add(Organization(id=org_id, slug=f"mp-{org_id.hex[:8]}", name="MultiPublish Org"))
        session.flush()
        user = session.scalar(select(User).where(User.identity_subject == "oidc|mpub-admin"))
        if user is None:
            user = User(identity_subject="oidc|mpub-admin", email="mpub@example.com", display_name="MultiPublish Admin")
            session.add(user)
            session.flush()
        session.add(OrganizationMembership(organization_id=org_id, user_id=user.id, role="administrator"))
        session.add_all([
            PublisherConnection(
                id=conn_tt,
                organization_id=org_id,
                provider="tiktok",
                provider_account_id="tt_acc_001",
                display_name="TikTok Official",
                encrypted_refresh_token=cipher.encrypt("tt-refresh-secret"),
                scopes={"granted": "video.publish"},
                status="active",
                connected_by_subject="oidc|mpub-admin",
            ),
            PublisherConnection(
                id=conn_yt,
                organization_id=org_id,
                provider="youtube",
                provider_account_id="UC_YT_001",
                display_name="YouTube Official",
                encrypted_refresh_token=cipher.encrypt("yt-refresh-secret"),
                scopes={"granted": "youtube.upload"},
                status="active",
                connected_by_subject="oidc|mpub-admin",
            ),
        ])
        proj = VideoProject(organization_id=org_id, title="Approved 4l Short", brief="Truthful multi-publish test")
        session.add(proj)
        session.flush()
        wf = WorkflowRun(
            id=wf_id,
            project_id=proj.id,
            state=WorkflowState.APPROVED.value,
            idempotency_key=f"mp-{wf_id.hex}",
            prompt_manifest={
                "music_attribution": {"attribution_required": True},
            },
            input_payload={},
        )
        session.add(wf)
        session.flush()
        asset = MediaAsset(
            id=asset_id,
            organization_id=org_id,
            workflow_run_id=wf_id,
            object_key=f"visionflow/{wf_id}/exports/final.mp4",
            media_kind="final_export",
            content_type="video/mp4",
            byte_size=4096,
            checksum_sha256=sha,
            metadata_json={"review_revision": 2},
            created_at=datetime.now(timezone.utc),
        )
        session.add(asset)
        session.flush()
        session.add(
            PublishApproval(
                workflow_run_id=wf_id,
                export_asset_id=asset_id,
                reviewer_subject="oidc|mpub-admin",
                decision="approved",
                note="Approved for 4l tests",
            )
        )
        session.commit()

    return {
        "org_id": org_id,
        "conn_tt": conn_tt,
        "conn_yt": conn_yt,
        "wf_id": wf_id,
        "asset_id": asset_id,
        "sha": sha,
        "cipher_key": test_cipher_key,
    }


def test_issue_youtube_manifest_logs_metadata_warnings_without_nameerror(isolated_pg) -> None:
    engine = isolated_pg
    ids = _seed_approved_tiktok_workflow(engine)

    recorded_warnings: list[str] = []
    orig_warning = integrations_router._bg_logger.warning

    def _capture_warning(msg: str, *args, **kwargs) -> None:
        recorded_warnings.append(msg % args if args else str(msg))
        orig_warning(msg, *args, **kwargs)

    with ExitStack() as stack:
        stack.enter_context(patch.object(integrations_router._bg_logger, "warning", side_effect=_capture_warning))
        stack.enter_context(
            patch.object(
                integrations_router.PrivateObjectPreviewIssuer,
                "from_env",
                return_value=SimpleNamespace(
                    issue_final_export=lambda **_kw: SimpleNamespace(
                        download_url="https://storage.example/final.mp4",
                        expires_in_seconds=300,
                    )
                ),
            )
        )
        stack.enter_context(
            patch.object(
                integrations_router.YouTubeAccessTokenRefresher,
                "refresh",
                return_value=SimpleNamespace(value="yt-access-token", expires_in_seconds=600),
            )
        )
        stack.enter_context(
            patch.object(
                integrations_router.YouTubePublisherSettings,
                "from_env",
                return_value=SimpleNamespace(client_id="cid", client_secret="csec", redirect_uri="https://api.example/cb"),
            )
        )
        stack.enter_context(
            patch.object(
                integrations_router.PublisherTokenCipher,
                "from_env",
                return_value=PublisherTokenCipher(Fernet(ids["cipher_key"].encode("ascii"))),
            )
        )
        with Session(engine) as session:
            wf = session.get(WorkflowRun, ids["wf_id"])
            assert wf is not None
            manifest = integrations_router._issue_youtube_manifest(session, wf, ids["org_id"], ids["conn_yt"])

    assert manifest.workflow_run_id == ids["wf_id"]
    assert any("MISSING_REQUIRED_MUSIC_ATTRIBUTION" in entry for entry in recorded_warnings), recorded_warnings


def test_multi_publish_tiktok_truthful_receipt_duplicate_block_and_lifecycle_protection(isolated_pg) -> None:
    engine = isolated_pg
    ids = _seed_approved_tiktok_workflow(engine)
    app, _ = _make_app(engine)
    client = TestClient(app)

    init_calls: list[dict[str, Any]] = []

    class FakeTikTokClient:
        def refresh_access_token(self, **_kw):
            return {"access_token": "tt-access-token"}

        def init_video_publish(self, **kwargs):
            init_calls.append(kwargs)
            return {"publish_id": "pub_tt_12345"}

    with ExitStack() as stack:
        stack.enter_context(patch.object(integrations_router, "TikTokApiClient", FakeTikTokClient))
        stack.enter_context(
            patch.object(
                integrations_router.TikTokPublisherSettings,
                "from_env",
                return_value=SimpleNamespace(client_key="tk", client_secret="ts", redirect_uri="https://api.example/tt"),
            )
        )
        stack.enter_context(
            patch.object(
                integrations_router.PublisherTokenCipher,
                "from_env",
                return_value=PublisherTokenCipher(Fernet(ids["cipher_key"].encode("ascii"))),
            )
        )
        stack.enter_context(
            patch.object(
                integrations_router.PrivateObjectPreviewIssuer,
                "from_env",
                return_value=SimpleNamespace(
                    issue_final_export=lambda **_kw: SimpleNamespace(
                        download_url="https://storage.example/final.mp4",
                        expires_in_seconds=300,
                    )
                ),
            )
        )

        payload = {
            "organization_id": str(ids["org_id"]),
            "workflow_run_id": str(ids["wf_id"]),
            "expected_revision": 2,
            "expected_artifact_sha256": ids["sha"],
            "targets": [
                {
                    "publisher_connection_id": str(ids["conn_tt"]),
                    "platform": "tiktok",
                    "post_mode": "DIRECT_POST",
                    "privacy_level": "PUBLIC_TO_EVERYONE",
                    "title": "Truthful TikTok Title",
                    "disable_comment": False,
                    "disable_duet": True,
                    "disable_stitch": True,
                    "is_aigc": True,
                }
            ],
        }
        r1 = client.post("/api/v1/integrations/multi-publish", json=payload)
        assert r1.status_code == 200, r1.text
        data = r1.json()
        assert len(data["results"]) == 1
        res0 = data["results"][0]
        assert res0["status"] == "publishing"
        assert res0["external_video_id"] == "pub_tt_12345"
        assert res0["external_url"] is None
        assert len(init_calls) == 1
        assert init_calls[0]["disable_stitch"] is True

        with Session(engine) as session:
            step = session.scalar(
                select(WorkflowStep).where(
                    WorkflowStep.workflow_run_id == ids["wf_id"],
                    WorkflowStep.step_key == f"publish:tiktok:{ids['conn_tt']}",
                )
            )
            assert step is not None
            assert step.state == "submitted"
            assert step.output_payload["publish_id"] == "pub_tt_12345"
            assert step.output_payload["artifact_checksum_sha256"] == ids["sha"]

        # Replay must be blocked 409 without invoking TikTok a second time
        r_replay = client.post("/api/v1/integrations/multi-publish", json=payload)
        assert r_replay.status_code == 409, r_replay.text
        assert len(init_calls) == 1

        # Active TikTok receipt protects workflow from delete/cancel even if force=true
        r_del = client.delete(f"/api/v1/workflows/{ids['wf_id']}?organization_id={ids['org_id']}&force=true")
        assert r_del.status_code == 409, r_del.text
        r_cancel = client.post(f"/api/v1/workflows/{ids['wf_id']}/cancel?organization_id={ids['org_id']}")
        assert r_cancel.status_code == 409, r_cancel.text


def test_multi_publish_tiktok_ambiguous_outcomes_block_retry(isolated_pg) -> None:
    engine = isolated_pg
    ids_timeout = _seed_approved_tiktok_workflow(engine)
    ids_missing_id = _seed_approved_tiktok_workflow(engine)
    app, _ = _make_app(engine)
    client = TestClient(app)

    calls = {"count": 0}

    class TimeoutTikTokClient:
        def refresh_access_token(self, **_kw):
            return {"access_token": "tt-access-token"}

        def init_video_publish(self, **_kw):
            calls["count"] += 1
            raise TikTokApiException("Read timed out", error_code=None, status_code=None)

    class MissingIdTikTokClient:
        def refresh_access_token(self, **_kw):
            return {"access_token": "tt-access-token"}

        def init_video_publish(self, **_kw):
            calls["count"] += 1
            return {}

    for ids, client_cls in ((ids_timeout, TimeoutTikTokClient), (ids_missing_id, MissingIdTikTokClient)):
        calls["count"] = 0
        with ExitStack() as stack:
            stack.enter_context(patch.object(integrations_router, "TikTokApiClient", client_cls))
            stack.enter_context(
                patch.object(
                    integrations_router.TikTokPublisherSettings,
                    "from_env",
                    return_value=SimpleNamespace(client_key="tk", client_secret="ts", redirect_uri="https://api.example/tt"),
                )
            )
            stack.enter_context(
                patch.object(
                    integrations_router.PublisherTokenCipher,
                    "from_env",
                    return_value=PublisherTokenCipher(Fernet(ids["cipher_key"].encode("ascii"))),
                )
            )
            stack.enter_context(
                patch.object(
                    integrations_router.PrivateObjectPreviewIssuer,
                    "from_env",
                    return_value=SimpleNamespace(
                        issue_final_export=lambda **_kw: SimpleNamespace(
                            download_url="https://storage.example/final.mp4",
                            expires_in_seconds=300,
                        )
                    ),
                )
            )
            body = {
                "organization_id": str(ids["org_id"]),
                "workflow_run_id": str(ids["wf_id"]),
                "expected_revision": 2,
                "expected_artifact_sha256": ids["sha"],
                "targets": [{"publisher_connection_id": str(ids["conn_tt"]), "platform": "tiktok"}],
            }
            r1 = client.post("/api/v1/integrations/multi-publish", json=body)
            assert r1.status_code == 200, r1.text
            assert r1.json()["results"][0]["status"] == "failed"

            with Session(engine) as session:
                step = session.scalar(
                    select(WorkflowStep).where(
                        WorkflowStep.workflow_run_id == ids["wf_id"],
                        WorkflowStep.step_key == f"publish:tiktok:{ids['conn_tt']}",
                    )
                )
                assert step is not None
                assert step.state == "reconciliation_required"

            r_replay = client.post("/api/v1/integrations/multi-publish", json=body)
            assert r_replay.status_code == 409, r_replay.text
            assert calls["count"] == 1


def test_multi_publish_tiktok_deterministic_4xx_allows_retry_and_input_validation(isolated_pg) -> None:
    engine = isolated_pg
    ids = _seed_approved_tiktok_workflow(engine)
    app, _ = _make_app(engine)
    client = TestClient(app)

    # 1. Input validation rejects duplicate connections, unknown platform, invalid post_mode/privacy_level
    r_dup = client.post(
        "/api/v1/integrations/multi-publish",
        json={
            "organization_id": str(ids["org_id"]),
            "workflow_run_id": str(ids["wf_id"]),
            "targets": [
                {"publisher_connection_id": str(ids["conn_tt"]), "platform": "tiktok"},
                {"publisher_connection_id": str(ids["conn_tt"]), "platform": "tiktok"},
            ],
        },
    )
    assert r_dup.status_code == 422

    r_plat = client.post(
        "/api/v1/integrations/multi-publish",
        json={
            "organization_id": str(ids["org_id"]),
            "workflow_run_id": str(ids["wf_id"]),
            "targets": [{"publisher_connection_id": str(ids["conn_tt"]), "platform": "instagram"}],
        },
    )
    assert r_plat.status_code == 422

    r_mode = client.post(
        "/api/v1/integrations/multi-publish",
        json={
            "organization_id": str(ids["org_id"]),
            "workflow_run_id": str(ids["wf_id"]),
            "targets": [{"publisher_connection_id": str(ids["conn_tt"]), "platform": "tiktok", "post_mode": "BAD"}],
        },
    )
    assert r_mode.status_code == 422

    # 2. Deterministic 401/403 from TikTok sets state='failed' so retry can proceed once fixed
    mode = {"fail": True}

    class FlakyAuthTikTokClient:
        def refresh_access_token(self, **_kw):
            return {"access_token": "tt-access-token"}

        def init_video_publish(self, **_kw):
            if mode["fail"]:
                raise TikTokApiException("Token invalid", error_code="access_token_invalid", status_code=401)
            return {"publish_id": "pub_tt_retry_ok"}

    with ExitStack() as stack:
        stack.enter_context(patch.object(integrations_router, "TikTokApiClient", FlakyAuthTikTokClient))
        stack.enter_context(
            patch.object(
                integrations_router.TikTokPublisherSettings,
                "from_env",
                return_value=SimpleNamespace(client_key="tk", client_secret="ts", redirect_uri="https://api.example/tt"),
            )
        )
        stack.enter_context(
            patch.object(
                integrations_router.PublisherTokenCipher,
                "from_env",
                return_value=PublisherTokenCipher(Fernet(ids["cipher_key"].encode("ascii"))),
            )
        )
        stack.enter_context(
            patch.object(
                integrations_router.PrivateObjectPreviewIssuer,
                "from_env",
                return_value=SimpleNamespace(
                    issue_final_export=lambda **_kw: SimpleNamespace(
                        download_url="https://storage.example/final.mp4",
                        expires_in_seconds=300,
                    )
                ),
            )
        )
        body = {
            "organization_id": str(ids["org_id"]),
            "workflow_run_id": str(ids["wf_id"]),
            "expected_revision": 2,
            "expected_artifact_sha256": ids["sha"],
            "targets": [{"publisher_connection_id": str(ids["conn_tt"]), "platform": "tiktok"}],
        }
        r1 = client.post("/api/v1/integrations/multi-publish", json=body)
        assert r1.status_code == 200
        assert r1.json()["results"][0]["status"] == "failed"

        with Session(engine) as session:
            step = session.scalar(
                select(WorkflowStep).where(
                    WorkflowStep.workflow_run_id == ids["wf_id"],
                    WorkflowStep.step_key == f"publish:tiktok:{ids['conn_tt']}",
                )
            )
            assert step is not None
            assert step.state == "failed"

        mode["fail"] = False
        r2 = client.post("/api/v1/integrations/multi-publish", json=body)
        assert r2.status_code == 200, r2.text
        assert r2.json()["results"][0]["status"] == "publishing"
        assert r2.json()["results"][0]["external_video_id"] == "pub_tt_retry_ok"

        with Session(engine) as session:
            step2 = session.scalar(
                select(WorkflowStep).where(
                    WorkflowStep.workflow_run_id == ids["wf_id"],
                    WorkflowStep.step_key == f"publish:tiktok:{ids['conn_tt']}",
                )
            )
            assert step2 is not None
            assert step2.state == "submitted"
            assert step2.attempt_count == 2


def test_youtube_complete_rejects_mismatched_video_url(isolated_pg, monkeypatch) -> None:
    engine = isolated_pg
    ids = _seed_approved_tiktok_workflow(engine)
    att_id = uuid.uuid4()
    lease_tok = "l" * 64
    with Session(engine) as session:
        wf = session.get(WorkflowRun, ids["wf_id"])
        assert wf is not None
        wf.state = WorkflowState.PUBLISHING.value
        session.add(
            WorkflowStep(
                workflow_run_id=wf.id,
                step_key="publish",
                state="PUBLISHING",
                output_payload={"publisher_connection_id": str(ids["conn_yt"])},
            )
        )
        from datetime import timedelta

        session.add(
            PublicationAttempt(
                id=att_id,
                workflow_run_id=wf.id,
                publisher_connection_id=ids["conn_yt"],
                attempt_number=1,
                state="uploading",
                lease_token=lease_tok,
                lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
                requested_by_subject="oidc|mpub-admin",
            )
        )
        session.commit()

    monkeypatch.setenv("VISIONFLOW_PUBLISHER_WORKER_SUBJECT", "service|publisher")
    app, ident = _make_app(engine)
    ident["value"] = VerifiedIdentity("service|publisher", None, "Publisher Worker", scopes=["publish:execute"])
    client = TestClient(app)

    r_att = client.post(
        f"/api/v1/integrations/youtube/publication-attempts/{att_id}/complete",
        json={
            "organization_id": str(ids["org_id"]),
            "publisher_connection_id": str(ids["conn_yt"]),
            "lease_token": lease_tok,
            "video_id": "abcDEF12345",
            "video_url": "https://www.youtube.com/watch?v=OTHER_VIDEO&extra=1",
        },
    )
    assert r_att.status_code == 422, r_att.text

    r_man = client.post(
        f"/api/v1/integrations/youtube/publish-manifests/{ids['wf_id']}/complete",
        json={
            "organization_id": str(ids["org_id"]),
            "publisher_connection_id": str(ids["conn_yt"]),
            "video_id": "abcDEF12345",
            "video_url": "https://www.youtube.com/watch?v=OTHER_VIDEO",
        },
    )
    assert r_man.status_code == 422, r_man.text


def test_rotated_oidc_sub_verified_email_authorized_across_routers_and_ast_guard(isolated_pg, monkeypatch) -> None:
    engine = isolated_pg
    org_id = uuid.uuid4()
    old_sub = "google-oauth2|old-sub-111"
    new_sub = "google-oauth2|rotated-sub-222"
    email = "rotated-operator@visionflow.test"

    with Session(engine) as session:
        session.add(Organization(id=org_id, slug=f"rot-{org_id.hex[:8]}", name="Rotated Sub Org"))
        session.flush()
        user = User(identity_subject=old_sub, email=email, display_name="Rotated Operator")
        session.add(user)
        session.flush()
        session.add(OrganizationMembership(organization_id=org_id, user_id=user.id, role="administrator"))
        session.commit()

    app, ident = _make_app(engine)
    ident["value"] = VerifiedIdentity(new_sub, email, "Rotated Operator", scopes=["publish:execute"])
    client = TestClient(app)

    # 1. Credentials router
    r_cred = client.get(f"/api/v1/organizations/{org_id}/provider-credentials")
    assert r_cred.status_code == 200, r_cred.text

    # 2. Prompts router
    r_prompt = client.get(f"/api/v1/organizations/{org_id}/prompts")
    assert r_prompt.status_code == 200, r_prompt.text

    # 3. Channel production schedules router
    r_sched = client.get(f"/api/v1/organizations/{org_id}/channel-production-schedules/nonexistent_profile")
    assert r_sched.status_code == 200, r_sched.text

    # 4. Creative sessions router (patch _get_manager to avoid live Gemini provider instantiation)
    from app.application.manage_creative_session import ManageCreativeSession
    from sqlalchemy.orm import sessionmaker as sa_sessionmaker

    SessionLocal = sa_sessionmaker(bind=engine)
    monkeypatch.setattr(
        creative_sessions_router,
        "_get_manager",
        lambda _s: ManageCreativeSession(session_maker=SessionLocal, provider_adapter=SimpleNamespace()),
    )
    r_cs_create = client.post(
        f"/api/v1/organizations/{org_id}/creative-sessions",
        json={"title": "Rotated Sub Session"},
    )
    assert r_cs_create.status_code == 200, r_cs_create.text
    sess_id = r_cs_create.json()["session_id"]
    r_cs_get = client.get(f"/api/v1/creative-sessions/{sess_id}?organization_id={org_id}")
    assert r_cs_get.status_code == 200, r_cs_get.text

    # 5. Workflows router (create + execution-context + creative-document + composition)
    r_wf = client.post(
        "/api/v1/workflows/short-form",
        headers={"Idempotency-Key": f"rot-idem-{uuid.uuid4().hex}"},
        json={
            "organization_id": str(org_id),
            "title": "Rotated Sub WF",
            "brief": "Verify email authz",
            "timezone": "Asia/Bangkok",
            "input_payload": {},
        },
    )
    assert r_wf.status_code in (200, 201), r_wf.text
    wf_id = r_wf.json()["workflow_run_id"]
    assert client.get(f"/api/v1/workflows/{wf_id}/execution-context?organization_id={org_id}").status_code == 200
    assert client.get(f"/api/v1/workflows/{wf_id}/creative-document?organization_id={org_id}").status_code in (200, 404)
    assert client.get(f"/api/v1/workflows/{wf_id}/composition?organization_id={org_id}").status_code in (200, 404)

    # 6. AST invariant across ALL router files: every human AuthorizeOrganization.require must pass verified_email/identity.email
    service_only_allowlist = {
        ("automation_batches.py", 204),  # internal batch worker using batch.requested_by_subject
        ("credentials.py", 224),         # resolve_provider_credentials (worker subject only)
        ("workflows.py", 1043),          # complete_narration (service subject only)
        ("workflows.py", 2979),          # register_legacy_job_mapping (service subject only)
        ("workflows.py", 3074),          # get_execution_context_by_job (service subject only)
    }
    router_dir = CONTROL_PLANE_ROOT / "app" / "routers"
    missing: list[tuple[str, int, str]] = []
    for py_file in sorted(router_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        # map function start lines to function names
        func_starts = {
            node.lineno: node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        del func_starts
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "require":
                src = ast.unparse(node)
                if "AuthorizeOrganization" in src or "authorization" in src.lower():
                    has_email = len(node.args) >= 4 or any(kw.arg == "verified_email" for kw in node.keywords)
                    if not has_email:
                        # Identify enclosing function name rather than brittle exact line numbers
                        missing.append((py_file.name, node.lineno, src))

    # Resolve enclosing function names cleanly for deterministic service-only exemption
    unexpected: list[str] = []
    allowed_funcs = {
        ("automation_batches.py", "dispatch_ready_automation_publications_once"),
        ("automation_batches.py", "_run_batch_worker_thread"),
        ("automation_batches.py", "_execute_automation_batch"),
        ("credentials.py", "resolve_provider_credentials"),
        ("workflows.py", "complete_narration"),
        ("workflows.py", "register_legacy_job_mapping"),
        ("workflows.py", "get_execution_context_by_job"),
    }
    for fname, lineno, src in missing:
        tree = ast.parse((router_dir / fname).read_text(encoding="utf-8"))
        owner = "<module>"
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                end = getattr(node, "end_lineno", lineno)
                if node.lineno <= lineno <= end:
                    owner = node.name
        if (fname, owner) not in allowed_funcs:
            unexpected.append(f"{fname}:{lineno} ({owner}) -> {src}")
    del service_only_allowlist
    assert not unexpected, f"Human router AuthorizeOrganization.require calls missing verified_email: {unexpected}"
