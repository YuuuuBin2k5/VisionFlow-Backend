"""Isolated PostgreSQL integration tests for dispatch-render fail-closed guards and reconciliation integrity."""
from __future__ import annotations

import hashlib
import os
import sys
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic import command as alembic_command
from alembic.config import Config
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

BACKEND_ROOT = Path(__file__).resolve().parents[1]
CONTROL_PLANE_ROOT = BACKEND_ROOT / "services" / "control-plane"
for path in (str(BACKEND_ROOT), str(CONTROL_PLANE_ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

from app.core.oidc import VerifiedIdentity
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
from app.routers.auth import require_identity
from app.routers.workflows import router as workflows_router


@pytest.fixture
def isolated_pg(monkeypatch):
    raw_url = os.getenv("VISIONFLOW_TEST_POSTGRES_URL")
    if not raw_url:
        pytest.skip("VISIONFLOW_TEST_POSTGRES_URL is required for PostgreSQL dispatch/reconcile tests")
    if not any(host in raw_url for host in ("127.0.0.1", "localhost")):
        pytest.fail("VISIONFLOW_TEST_POSTGRES_URL must target localhost for isolated test schemas")

    schema = f"vf_disp_{uuid.uuid4().hex}"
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
        "value": VerifiedIdentity("oidc|disp-admin-a", "da@example.com", "Dispatch Admin A")
    }
    app = FastAPI()
    app.include_router(workflows_router)

    def _override_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_session] = _override_session
    app.dependency_overrides[require_identity] = lambda: active_identity["value"]
    return app, active_identity


def test_dispatch_render_fail_closed_state_guard_and_key_filtering(isolated_pg, monkeypatch) -> None:
    engine = isolated_pg
    org_a = uuid.uuid4()
    wf_draft, wf_approved, wf_publishing, wf_published, wf_canceled = (uuid.uuid4() for _ in range(5))

    with Session(engine) as session:
        session.add(Organization(id=org_a, slug=f"da-{org_a.hex[:8]}", name="Dispatch Org A"))
        session.flush()
        u_a = User(identity_subject="oidc|disp-admin-a", email="da@example.com", display_name="Dispatch Admin A")
        session.add(u_a)
        session.flush()
        session.add(OrganizationMembership(organization_id=org_a, user_id=u_a.id, role="administrator"))
        proj = VideoProject(organization_id=org_a, title="Dispatch Project", brief="Fail-closed checks")
        session.add(proj)
        session.flush()
        session.add_all([
            WorkflowRun(id=wf_draft, project_id=proj.id, state=WorkflowState.DRAFT.value, idempotency_key=f"dd-{wf_draft.hex}", input_payload={}),
            WorkflowRun(id=wf_approved, project_id=proj.id, state=WorkflowState.APPROVED.value, idempotency_key=f"da-{wf_approved.hex}", input_payload={}),
            WorkflowRun(id=wf_publishing, project_id=proj.id, state=WorkflowState.PUBLISHING.value, idempotency_key=f"dp-{wf_publishing.hex}", input_payload={}),
            WorkflowRun(id=wf_published, project_id=proj.id, state=WorkflowState.PUBLISHED.value, idempotency_key=f"du-{wf_published.hex}", input_payload={}),
            WorkflowRun(id=wf_canceled, project_id=proj.id, state=WorkflowState.CANCELED.value, idempotency_key=f"dc-{wf_canceled.hex}", input_payload={}),
        ])
        session.commit()

    app, _ = _make_app(engine)
    client = TestClient(app)

    outbound_calls: list[tuple[str, dict]] = []

    def _fake_post(url: str, json: dict | None = None, **_kwargs):
        outbound_calls.append((url, dict(json or {})))
        return type("Resp", (), {"status_code": 200})()

    with patch("app.routers.workflows._requests_mod.post", side_effect=_fake_post):
        # 1. Missing or invalid MODAL_WEBHOOK_URL returns 503 without mutating DB or calling outbound
        monkeypatch.delenv("MODAL_WEBHOOK_URL", raising=False)
        r_missing_modal = client.post(
            f"/workflows/{wf_draft}/dispatch-render",
            json={"organization_id": str(org_a), "render_target": "MODAL", "extra_payload": {"script": "test"}},
        )
        assert r_missing_modal.status_code == 503, r_missing_modal.text

        monkeypatch.setenv("MODAL_WEBHOOK_URL", "https://evil.example/webhook")
        r_bad_modal = client.post(
            f"/workflows/{wf_draft}/dispatch-render",
            json={"organization_id": str(org_a), "render_target": "MODAL"},
        )
        assert r_bad_modal.status_code == 503, r_bad_modal.text

        # 2. Missing or malformed GITHUB_REPO returns 503
        monkeypatch.delenv("GITHUB_REPO", raising=False)
        r_missing_gh = client.post(
            f"/workflows/{wf_draft}/dispatch-render",
            json={"organization_id": str(org_a), "render_target": "GITHUB"},
        )
        assert r_missing_gh.status_code == 503, r_missing_gh.text

        monkeypatch.setenv("GITHUB_REPO", "not-a-repo")
        r_bad_gh = client.post(
            f"/workflows/{wf_draft}/dispatch-render",
            json={"organization_id": str(org_a), "render_target": "GITHUB"},
        )
        assert r_bad_gh.status_code == 503, r_bad_gh.text

        # 3. Unknown render_target returns 422
        r_unknown = client.post(
            f"/workflows/{wf_draft}/dispatch-render",
            json={"organization_id": str(org_a), "render_target": "CUSTOM"},
        )
        assert r_unknown.status_code == 422, r_unknown.text

        with Session(engine) as db:
            row = db.get(WorkflowRun, wf_draft)
            assert row is not None and row.state == WorkflowState.DRAFT.value
            assert row.input_payload == {}
        assert outbound_calls == []

        # 4. Valid MODAL_WEBHOOK_URL still blocks non-dispatchable states with 409
        monkeypatch.setenv("MODAL_WEBHOOK_URL", "https://tenant-runner.modal.run")
        for blocked_wf in (wf_approved, wf_publishing, wf_published, wf_canceled):
            r_blocked = client.post(
                f"/workflows/{blocked_wf}/dispatch-render",
                json={"organization_id": str(org_a), "render_target": "MODAL"},
            )
            assert r_blocked.status_code == 409, f"{blocked_wf}: {r_blocked.status_code} {r_blocked.text}"
        assert outbound_calls == []

        # 5. Valid dispatch on DRAFT filters reserved & underscore keys and commits QUEUED
        r_ok = client.post(
            f"/workflows/{wf_draft}/dispatch-render",
            json={
                "organization_id": str(org_a),
                "render_target": "MODAL",
                "extra_payload": {
                    "title": "Rendered Clip",
                    "production_intake": True,
                    "voice_dispatch_started": True,
                    "approved_revision": 99,
                    "approved_artifact_sha256": "0" * 64,
                    "organization_id": str(uuid.uuid4()),
                    "_internal": "drop",
                },
            },
        )
        assert r_ok.status_code == 200, r_ok.text
        assert len(outbound_calls) == 1
        assert outbound_calls[0][0] == "https://tenant-runner.modal.run"

        with Session(engine) as db:
            row = db.get(WorkflowRun, wf_draft)
            assert row is not None and row.state == WorkflowState.QUEUED.value
            payload = row.input_payload or {}
            assert payload.get("title") == "Rendered Clip"
            assert payload.get("render_target") == "MODAL"
            for forbidden in ("production_intake", "voice_dispatch_started", "approved_revision", "approved_artifact_sha256", "_internal"):
                assert forbidden not in payload


def test_failed_publications_binding_and_reconcile_published_integrity(isolated_pg) -> None:
    engine = isolated_pg
    org_a, org_b = uuid.uuid4(), uuid.uuid4()
    conn_a = uuid.uuid4()
    wf_failed, wf_publishing, wf_requested = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    asset_failed = uuid.uuid4()
    att_uploading, att_requested = uuid.uuid4(), uuid.uuid4()
    sha_failed = hashlib.sha256(b"failed-export").hexdigest()

    with Session(engine) as session:
        session.add_all([
            Organization(id=org_a, slug=f"ra-{org_a.hex[:8]}", name="Reconcile Org A"),
            Organization(id=org_b, slug=f"rb-{org_b.hex[:8]}", name="Reconcile Org B"),
        ])
        session.flush()
        u_a = User(identity_subject="oidc|disp-admin-a", email="da@example.com", display_name="Dispatch Admin A")
        u_b = User(identity_subject="oidc|disp-admin-b", email="db@example.com", display_name="Dispatch Admin B")
        session.add_all([u_a, u_b])
        session.flush()
        session.add_all([
            OrganizationMembership(organization_id=org_a, user_id=u_a.id, role="administrator"),
            OrganizationMembership(organization_id=org_b, user_id=u_b.id, role="administrator"),
            PublisherConnection(
                id=conn_a,
                organization_id=org_a,
                provider="youtube",
                provider_account_id="UC_RECON_A",
                display_name="Recon Channel",
                encrypted_refresh_token="enc",
                scopes={"scope": "youtube.upload"},
                status="active",
                connected_by_subject="oidc|disp-admin-a",
            ),
        ])
        proj = VideoProject(organization_id=org_a, title="Reconcile Video", brief="Verify UX-06 failed binding & reconcile")
        session.add(proj)
        session.flush()
        session.add_all([
            WorkflowRun(id=wf_failed, project_id=proj.id, state=WorkflowState.FAILED.value, failure_code="YOUTUBE_UPLOAD_FAILED", idempotency_key=f"rf-{wf_failed.hex}"),
            WorkflowRun(id=wf_publishing, project_id=proj.id, state=WorkflowState.PUBLISHING.value, idempotency_key=f"rp-{wf_publishing.hex}"),
            WorkflowRun(id=wf_requested, project_id=proj.id, state=WorkflowState.PUBLISHING.value, idempotency_key=f"rq-{wf_requested.hex}"),
        ])
        session.flush()
        session.add(
            WorkflowStep(
                workflow_run_id=wf_failed,
                step_key="failure",
                state="FAILED",
                output_payload={"provider": "youtube", "failure_code": "YOUTUBE_UPLOAD_FAILED"},
            )
        )
        session.add(
            MediaAsset(
                id=asset_failed,
                organization_id=org_a,
                workflow_run_id=wf_failed,
                object_key=f"visionflow/{wf_failed}/final.mp4",
                media_kind="final_export",
                content_type="video/mp4",
                byte_size=2048,
                checksum_sha256=sha_failed,
                metadata_json={"review_revision": 3},
            )
        )
        session.flush()
        session.add(
            PublishApproval(
                workflow_run_id=wf_failed,
                export_asset_id=asset_failed,
                reviewer_subject="oidc|disp-admin-a",
                decision="approved",
                note="Approved rev 3",
            )
        )
        session.add_all([
            PublicationAttempt(
                id=att_uploading,
                workflow_run_id=wf_publishing,
                publisher_connection_id=conn_a,
                attempt_number=1,
                state="uploading",
                requested_by_subject="oidc|disp-admin-a",
            ),
            PublicationAttempt(
                id=att_requested,
                workflow_run_id=wf_requested,
                publisher_connection_id=conn_a,
                attempt_number=1,
                state="requested",
                requested_by_subject="oidc|disp-admin-a",
            ),
        ])
        session.commit()

    app, active_identity = _make_app(engine)
    client = TestClient(app)

    # 1. failed-publications returns approved_revision and approved_artifact_sha256
    r_failed = client.get(f"/organizations/{org_a}/failed-publications")
    assert r_failed.status_code == 200, r_failed.text
    items = r_failed.json()["items"]
    assert len(items) == 1
    assert items[0]["workflow_run_id"] == str(wf_failed)
    assert items[0]["approved_revision"] == 3
    assert items[0]["approved_artifact_sha256"] == sha_failed

    # 2. Cross-tenant reconcile blocked (403 for wrong org, 404 for own org querying org_a's workflow)
    active_identity["value"] = VerifiedIdentity("oidc|disp-admin-b", "db@example.com", "Dispatch Admin B")
    r_xtenant = client.post(
        f"/workflows/{wf_publishing}/publication-attempts/{att_uploading}/reconcile-published",
        json={"organization_id": str(org_a), "video_id": "dQw4w9WgXcQ", "video_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
    )
    assert r_xtenant.status_code == 403
    r_xwf = client.post(
        f"/workflows/{wf_publishing}/publication-attempts/{att_uploading}/reconcile-published",
        json={"organization_id": str(org_b), "video_id": "dQw4w9WgXcQ", "video_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
    )
    assert r_xwf.status_code == 404

    active_identity["value"] = VerifiedIdentity("oidc|disp-admin-a", "da@example.com", "Dispatch Admin A")

    # 3. Validation errors -> 422
    assert client.post(
        f"/workflows/{wf_publishing}/publication-attempts/{att_uploading}/reconcile-published",
        json={"organization_id": str(org_a), "video_id": "bad/id", "video_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
    ).status_code == 422
    assert client.post(
        f"/workflows/{wf_publishing}/publication-attempts/{att_uploading}/reconcile-published",
        json={"organization_id": str(org_a), "video_id": "dQw4w9WgXcQ", "video_url": "https://www.youtube.com/watch?v=OTHERID"},
    ).status_code == 422
    assert client.post(
        f"/workflows/{wf_publishing}/publication-attempts/{att_uploading}/reconcile-published",
        json={"organization_id": str(org_a), "video_id": "dQw4w9WgXcQ", "video_url": "https://youtu.be/dQw4w9WgXcQ"},
    ).status_code == 422

    # 4. Attempt not in uploading state -> 409
    assert client.post(
        f"/workflows/{wf_requested}/publication-attempts/{att_requested}/reconcile-published",
        json={"organization_id": str(org_a), "video_id": "dQw4w9WgXcQ", "video_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
    ).status_code == 409

    # 5. Valid reconcile -> 200 and updates both WorkflowRun & PublicationAttempt
    r_ok = client.post(
        f"/workflows/{wf_publishing}/publication-attempts/{att_uploading}/reconcile-published",
        json={
            "organization_id": str(org_a),
            "video_id": " dQw4w9WgXcQ ",
            "video_url": " https://www.youtube.com/watch?v=dQw4w9WgXcQ ",
        },
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["state"] == WorkflowState.PUBLISHED.value

    with Session(engine) as db:
        wf_row = db.get(WorkflowRun, wf_publishing)
        att_row = db.get(PublicationAttempt, att_uploading)
        assert wf_row is not None and wf_row.state == WorkflowState.PUBLISHED.value
        assert att_row is not None and att_row.state == "succeeded"
        assert att_row.external_video_id == "dQw4w9WgXcQ"
        assert att_row.external_url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
