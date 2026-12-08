"""Isolated PostgreSQL integration tests for Cloud Video Vault safety and truthful status classification."""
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
from sqlalchemy import create_engine, select, text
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
)
from app.routers.auth import require_identity
from app.routers.video_vault import router as video_vault_router


@pytest.fixture
def isolated_pg(monkeypatch):
    raw_url = os.getenv("VISIONFLOW_TEST_POSTGRES_URL")
    if not raw_url:
        pytest.skip("VISIONFLOW_TEST_POSTGRES_URL is required for PostgreSQL video_vault tests")
    if not any(host in raw_url for host in ("127.0.0.1", "localhost")):
        pytest.fail("VISIONFLOW_TEST_POSTGRES_URL must target localhost for isolated test schemas")

    schema = f"vf_vault_{uuid.uuid4().hex}"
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
        yield engine, scoped_url
    finally:
        engine.dispose()
        drop = create_engine(raw_url)
        with drop.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        drop.dispose()


def _make_app(engine):
    active_identity: dict[str, VerifiedIdentity] = {
        "value": VerifiedIdentity("oidc|vault-admin-a", "va@example.com", "Vault Admin A")
    }
    app = FastAPI()
    app.include_router(video_vault_router)

    def _override_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_session] = _override_session
    app.dependency_overrides[require_identity] = lambda: active_identity["value"]
    return app, active_identity


def test_video_vault_removes_r2_leak_fixes_statuses_and_blocks_deleting_approved_or_active_exports(isolated_pg) -> None:
    engine, _ = isolated_pg
    org_a, org_b = uuid.uuid4(), uuid.uuid4()
    conn_a = uuid.uuid4()
    wf_approved, wf_publishing, wf_active_retry, wf_canceled, wf_succeeded = (
        uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    )
    a_approved, a_publishing, a_active_retry, a_canceled, a_succeeded = (
        uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    )
    sha = hashlib.sha256(b"vault-fixture").hexdigest()

    with Session(engine) as session:
        session.add_all([
            Organization(id=org_a, slug=f"va-{org_a.hex[:8]}", name="Vault Org A"),
            Organization(id=org_b, slug=f"vb-{org_b.hex[:8]}", name="Vault Org B"),
        ])
        session.flush()
        u_a = User(identity_subject="oidc|vault-admin-a", email="va@example.com", display_name="Vault Admin A")
        u_b = User(identity_subject="oidc|vault-admin-b", email="vb@example.com", display_name="Vault Admin B")
        session.add_all([u_a, u_b])
        session.flush()
        session.add_all([
            OrganizationMembership(organization_id=org_a, user_id=u_a.id, role="administrator"),
            OrganizationMembership(organization_id=org_b, user_id=u_b.id, role="administrator"),
            PublisherConnection(
                id=conn_a,
                organization_id=org_a,
                provider="youtube",
                provider_account_id="UC_VAULT_A",
                display_name="Vault Channel",
                encrypted_refresh_token="enc",
                scopes={"scope": "youtube.upload"},
                status="active",
                connected_by_subject="oidc|vault-admin-a",
            ),
        ])
        proj = VideoProject(organization_id=org_a, title="Vault Video", brief="Test vault")
        session.add(proj)
        session.flush()
        session.add_all([
            WorkflowRun(id=wf_approved, project_id=proj.id, state=WorkflowState.APPROVED.value, idempotency_key=f"va-{wf_approved.hex}"),
            WorkflowRun(id=wf_publishing, project_id=proj.id, state=WorkflowState.PUBLISHING.value, idempotency_key=f"vp-{wf_publishing.hex}"),
            WorkflowRun(id=wf_active_retry, project_id=proj.id, state=WorkflowState.FAILED.value, idempotency_key=f"vr-{wf_active_retry.hex}"),
            WorkflowRun(id=wf_canceled, project_id=proj.id, state=WorkflowState.CANCELED.value, idempotency_key=f"vc-{wf_canceled.hex}"),
            WorkflowRun(id=wf_succeeded, project_id=proj.id, state=WorkflowState.PUBLISHED.value, idempotency_key=f"vs-{wf_succeeded.hex}"),
        ])
        session.flush()
        session.add_all([
            MediaAsset(id=a_approved, organization_id=org_a, workflow_run_id=wf_approved, object_key=f"visionflow/{wf_approved}/final.mp4", media_kind="final_export", content_type="video/mp4", byte_size=100, checksum_sha256=sha, metadata_json={}),
            MediaAsset(id=a_publishing, organization_id=org_a, workflow_run_id=wf_publishing, object_key=f"visionflow/{wf_publishing}/final.mp4", media_kind="final_export", content_type="video/mp4", byte_size=200, checksum_sha256=sha, metadata_json={}),
            MediaAsset(id=a_active_retry, organization_id=org_a, workflow_run_id=wf_active_retry, object_key=f"visionflow/{wf_active_retry}/final.mp4", media_kind="final_export", content_type="video/mp4", byte_size=300, checksum_sha256=sha, metadata_json={}),
            MediaAsset(id=a_canceled, organization_id=org_a, workflow_run_id=wf_canceled, object_key=f"visionflow/{wf_canceled}/final.mp4", media_kind="final_export", content_type="video/mp4", byte_size=400, checksum_sha256=sha, metadata_json={}),
            MediaAsset(id=a_succeeded, organization_id=org_a, workflow_run_id=wf_succeeded, object_key=f"visionflow/{wf_succeeded}/final.mp4", media_kind="final_export", content_type="video/mp4", byte_size=500, checksum_sha256=sha, metadata_json={}),
        ])
        session.flush()
        session.add(
            PublishApproval(
                workflow_run_id=wf_approved,
                export_asset_id=a_approved,
                reviewer_subject="oidc|vault-admin-a",
                decision="approved",
                note="Keep me safe",
            )
        )
        session.add_all([
            PublicationAttempt(
                workflow_run_id=wf_active_retry,
                publisher_connection_id=conn_a,
                attempt_number=1,
                state="uploading",
                requested_by_subject="oidc|vault-admin-a",
            ),
            PublicationAttempt(
                workflow_run_id=wf_succeeded,
                publisher_connection_id=conn_a,
                attempt_number=1,
                state="succeeded",
                requested_by_subject="oidc|vault-admin-a",
            ),
        ])
        session.commit()

    app, active_identity = _make_app(engine)
    client = TestClient(app)

    # 1. Cross-tenant caller receives 403 on list & deletes
    active_identity["value"] = VerifiedIdentity("oidc|vault-admin-b", "vb@example.com", "Vault Admin B")
    assert client.get(f"/organizations/{org_a}/video-vault").status_code == 403
    assert client.delete(f"/organizations/{org_a}/video-vault/{a_canceled}").status_code == 403
    assert client.request("DELETE", f"/organizations/{org_a}/video-vault/bulk", json={"asset_ids": [str(a_canceled)]}).status_code == 403

    # 2. Listing without R2 config returns download_url="" (no hardcoded private R2 bucket URL),
    # counts CANCELED in failed_or_cancelled_count, and classifies PublicationAttempt(state="succeeded") as published.
    active_identity["value"] = VerifiedIdentity("oidc|vault-admin-a", "va@example.com", "Vault Admin A")
    listing = client.get(f"/organizations/{org_a}/video-vault")
    assert listing.status_code == 200, listing.text
    body = listing.json()
    assert body["failed_or_cancelled_count"] == 2  # wf_active_retry (FAILED) + wf_canceled (CANCELED)
    assert body["published_count"] == 1
    by_id = {row["id"]: row for row in body["items"]}
    assert by_id[str(a_canceled)]["download_url"] == ""
    assert "ec302240fdb8cad9ae6c9b685f14eeec" not in listing.text
    assert by_id[str(a_succeeded)]["publication_state"] == "published"

    failed_filtered = client.get(f"/organizations/{org_a}/video-vault?filter=failed")
    assert failed_filtered.status_code == 200
    assert str(a_canceled) in {row["id"] for row in failed_filtered.json()["items"]}

    # 3. Single and bulk delete MUST reject APPROVED, PUBLISHING, and active-attempt assets with 409 before touching R2
    deleted_keys: list[str] = []
    with patch("app.routers.video_vault._delete_r2_object", side_effect=lambda key: deleted_keys.append(key)):
        for protected_id in (a_approved, a_publishing, a_active_retry):
            r = client.delete(f"/organizations/{org_a}/video-vault/{protected_id}")
            assert r.status_code == 409, f"Expected 409 for {protected_id}, got {r.status_code}: {r.text}"
        r_bulk = client.request(
            "DELETE",
            f"/organizations/{org_a}/video-vault/bulk",
            json={"asset_ids": [str(a_canceled), str(a_approved)]},
        )
        assert r_bulk.status_code == 409, r_bulk.text
        assert deleted_keys == []

        with Session(engine) as db:
            assert db.get(MediaAsset, a_approved) is not None
            assert db.get(MediaAsset, a_canceled) is not None
            assert db.scalar(select(PublishApproval).where(PublishApproval.workflow_run_id == wf_approved)) is not None

        # 4. Canceled workflow export CAN be deleted safely when not approved/active
        r_ok = client.delete(f"/organizations/{org_a}/video-vault/{a_canceled}")
        assert r_ok.status_code == 204, r_ok.text
        assert deleted_keys == [f"visionflow/{wf_canceled}/final.mp4"]
        with Session(engine) as db:
            assert db.get(MediaAsset, a_canceled) is None
