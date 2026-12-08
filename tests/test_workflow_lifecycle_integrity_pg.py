"""Isolated PostgreSQL integration tests for workflow lifecycle integrity (/transitions, cancel, delete, batch cleanup, schedule permissions)."""
from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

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
    AutomationBatch,
    AutomationJob,
    Organization,
    OrganizationMembership,
    PublicationAttempt,
    PublisherConnection,
    User,
    VideoProject,
    WorkflowRun,
)
from app.routers.auth import require_identity
from app.routers.automation_batches import router as automation_batches_router
from app.routers.workflows import router as workflows_router


@pytest.fixture
def isolated_pg(monkeypatch):
    raw_url = os.getenv("VISIONFLOW_TEST_POSTGRES_URL")
    if not raw_url:
        pytest.skip("VISIONFLOW_TEST_POSTGRES_URL is required for PostgreSQL workflow lifecycle tests")
    if not any(host in raw_url for host in ("127.0.0.1", "localhost")):
        pytest.fail("VISIONFLOW_TEST_POSTGRES_URL must target localhost for isolated test schemas")

    schema = f"vf_wflife_{uuid.uuid4().hex}"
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
        "value": VerifiedIdentity("oidc|wf-admin-a", "wfa@example.com", "WF Admin A")
    }
    app = FastAPI()
    app.include_router(workflows_router)
    app.include_router(automation_batches_router)

    def _override_session():
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_session] = _override_session
    app.dependency_overrides[require_identity] = lambda: active_identity["value"]
    return app, active_identity


def test_transitions_delete_and_cancel_protect_approval_and_publication_states(isolated_pg) -> None:
    engine = isolated_pg
    org_a = uuid.uuid4()
    conn_a = uuid.uuid4()
    wf_queued, wf_approval_pending, wf_approved, wf_publishing, wf_published, wf_failed_active_attempt, wf_rendering, wf_canceled = (
        uuid.uuid4() for _ in range(8)
    )

    with Session(engine) as session:
        session.add(Organization(id=org_a, slug=f"wfa-{org_a.hex[:8]}", name="WF Org A"))
        session.flush()
        u_a = User(identity_subject="oidc|wf-admin-a", email="wfa@example.com", display_name="WF Admin A")
        session.add(u_a)
        session.flush()
        session.add(OrganizationMembership(organization_id=org_a, user_id=u_a.id, role="administrator"))
        session.add(
            PublisherConnection(
                id=conn_a,
                organization_id=org_a,
                provider="youtube",
                provider_account_id="UC_WF_A",
                display_name="WF Channel A",
                encrypted_refresh_token="enc",
                scopes={"scope": "youtube.upload"},
                status="active",
                connected_by_subject="oidc|wf-admin-a",
            )
        )
        proj = VideoProject(organization_id=org_a, title="Lifecycle Guard", brief="Test invariants")
        session.add(proj)
        session.flush()
        session.add_all([
            WorkflowRun(id=wf_queued, project_id=proj.id, state=WorkflowState.QUEUED.value, idempotency_key=f"q-{wf_queued.hex}"),
            WorkflowRun(id=wf_approval_pending, project_id=proj.id, state=WorkflowState.APPROVAL_PENDING.value, idempotency_key=f"ap-{wf_approval_pending.hex}"),
            WorkflowRun(id=wf_approved, project_id=proj.id, state=WorkflowState.APPROVED.value, idempotency_key=f"a-{wf_approved.hex}"),
            WorkflowRun(id=wf_publishing, project_id=proj.id, state=WorkflowState.PUBLISHING.value, idempotency_key=f"pg-{wf_publishing.hex}"),
            WorkflowRun(id=wf_published, project_id=proj.id, state=WorkflowState.PUBLISHED.value, idempotency_key=f"pd-{wf_published.hex}"),
            WorkflowRun(id=wf_failed_active_attempt, project_id=proj.id, state=WorkflowState.FAILED.value, idempotency_key=f"fa-{wf_failed_active_attempt.hex}"),
            WorkflowRun(id=wf_rendering, project_id=proj.id, state=WorkflowState.RENDERING.value, idempotency_key=f"r-{wf_rendering.hex}"),
            WorkflowRun(id=wf_canceled, project_id=proj.id, state=WorkflowState.CANCELED.value, idempotency_key=f"c-{wf_canceled.hex}"),
        ])
        session.flush()
        session.add_all([
            PublicationAttempt(
                workflow_run_id=wf_publishing,
                publisher_connection_id=conn_a,
                attempt_number=1,
                state="uploading",
                requested_by_subject="oidc|wf-admin-a",
            ),
            PublicationAttempt(
                workflow_run_id=wf_failed_active_attempt,
                publisher_connection_id=conn_a,
                attempt_number=1,
                state="pending",
                requested_by_subject="oidc|wf-admin-a",
            ),
        ])
        session.commit()

    app, _ = _make_app(engine)
    client = TestClient(app)

    # 1. /transitions blocks direct progression to APPROVED, PUBLISHING, PUBLISHED and active PUBLISHING->FAILED
    for wf_id, exp, tgt in (
        (wf_approval_pending, "APPROVAL_PENDING", "APPROVED"),
        (wf_approved, "APPROVED", "PUBLISHING"),
        (wf_publishing, "PUBLISHING", "PUBLISHED"),
        (wf_publishing, "PUBLISHING", "FAILED"),
    ):
        r = client.post(
            f"/workflows/{wf_id}/transitions",
            json={"organization_id": str(org_a), "expected_state": exp, "target_state": tgt, "output_payload": {}},
        )
        assert r.status_code == 409, f"Expected 409 for {exp}->{tgt}, got {r.status_code}: {r.text}"

    # Still allows legitimate worker progression QUEUED -> PLANNING
    r_ok_trans = client.post(
        f"/workflows/{wf_queued}/transitions",
        json={"organization_id": str(org_a), "expected_state": "QUEUED", "target_state": "PLANNING", "output_payload": {}},
    )
    assert r_ok_trans.status_code == 200, r_ok_trans.text
    assert r_ok_trans.json()["state"] == "PLANNING"

    # 2. DELETE (single even force=true, and bulk) blocks APPROVED, PUBLISHING, active attempt, and force=false RENDERING
    for protected_wf in (wf_approved, wf_publishing, wf_failed_active_attempt):
        r_del = client.delete(f"/workflows/{protected_wf}?organization_id={org_a}&force=true")
        assert r_del.status_code == 409, f"Expected 409 for force delete {protected_wf}, got {r_del.status_code}: {r_del.text}"

    assert client.delete(f"/workflows/{wf_rendering}?organization_id={org_a}&force=false").status_code == 409

    r_bulk = client.request(
        "DELETE",
        f"/organizations/{org_a}/workflows/bulk",
        json={
            "organization_id": str(org_a),
            "workflow_run_ids": [str(wf_approved), str(wf_publishing), str(wf_failed_active_attempt), str(wf_canceled)],
        },
    )
    assert r_bulk.status_code == 200, r_bulk.text
    bulk_body = r_bulk.json()
    assert bulk_body["deleted_count"] == 1
    assert set(bulk_body["failed_ids"]) == {str(wf_approved), str(wf_publishing), str(wf_failed_active_attempt)}

    with Session(engine) as db:
        assert db.get(WorkflowRun, wf_canceled) is None
        assert db.get(WorkflowRun, wf_approved) is not None
        assert db.get(WorkflowRun, wf_publishing) is not None
        assert db.get(WorkflowRun, wf_failed_active_attempt) is not None

    # 3. /cancel blocks PUBLISHED, PUBLISHING, and active attempt workflows; allows active render + idempotent CANCELED
    for blocked_cancel in (wf_published, wf_publishing, wf_failed_active_attempt):
        rc = client.post(f"/workflows/{blocked_cancel}/cancel?organization_id={org_a}")
        assert rc.status_code == 409, f"Expected 409 cancel for {blocked_cancel}, got {rc.status_code}: {rc.text}"

    rc_render = client.post(f"/workflows/{wf_rendering}/cancel?organization_id={org_a}")
    assert rc_render.status_code == 200, rc_render.text
    assert rc_render.json()["state"] == "CANCELED"

    rc_idem = client.post(f"/workflows/{wf_rendering}/cancel?organization_id={org_a}")
    assert rc_idem.status_code == 200, rc_idem.text
    assert rc_idem.json()["state"] == "CANCELED"


def test_automation_cleanup_cancel_and_schedule_enforce_tenant_and_permission_boundaries(isolated_pg) -> None:
    engine = isolated_pg
    org_a, org_b = uuid.uuid4(), uuid.uuid4()
    conn_a = uuid.uuid4()
    batch_cancel_id, batch_orphan_id, batch_sched_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    job_sched_id = uuid.uuid4()
    wf_a_queued, wf_a_publishing, wf_a_approved, wf_a_active_q, wf_b_foreign = (uuid.uuid4() for _ in range(5))

    with Session(engine) as session:
        session.add_all([
            Organization(id=org_a, slug=f"baa-{org_a.hex[:8]}", name="Batch Org A"),
            Organization(id=org_b, slug=f"bab-{org_b.hex[:8]}", name="Batch Org B"),
        ])
        session.flush()
        u_admin = User(identity_subject="oidc|wf-admin-a", email="wfa@example.com", display_name="WF Admin A")
        u_svc = User(identity_subject="oidc|wf-service-a", email="wfs@example.com", display_name="WF Service A")
        session.add_all([u_admin, u_svc])
        session.flush()
        session.add_all([
            OrganizationMembership(organization_id=org_a, user_id=u_admin.id, role="administrator"),
            OrganizationMembership(organization_id=org_a, user_id=u_svc.id, role="service"),
            PublisherConnection(
                id=conn_a,
                organization_id=org_a,
                provider="youtube",
                provider_account_id="UC_BATCH_A",
                display_name="Batch Channel A",
                encrypted_refresh_token="enc",
                scopes={"scope": "youtube.upload"},
                status="active",
                connected_by_subject="oidc|wf-admin-a",
            ),
        ])
        proj_a = VideoProject(organization_id=org_a, title="Proj A", brief="A")
        proj_b = VideoProject(organization_id=org_b, title="Proj B", brief="B")
        session.add_all([proj_a, proj_b])
        session.flush()

        session.add_all([
            WorkflowRun(id=wf_a_queued, project_id=proj_a.id, state=WorkflowState.QUEUED.value, idempotency_key=f"aq-{wf_a_queued.hex}"),
            WorkflowRun(id=wf_a_publishing, project_id=proj_a.id, state=WorkflowState.PUBLISHING.value, idempotency_key=f"apg-{wf_a_publishing.hex}"),
            WorkflowRun(id=wf_a_approved, project_id=proj_a.id, state=WorkflowState.APPROVED.value, idempotency_key=f"aap-{wf_a_approved.hex}"),
            WorkflowRun(id=wf_a_active_q, project_id=proj_a.id, state=WorkflowState.QUEUED.value, idempotency_key=f"aaq-{wf_a_active_q.hex}"),
            WorkflowRun(id=wf_b_foreign, project_id=proj_b.id, state=WorkflowState.QUEUED.value, idempotency_key=f"bf-{wf_b_foreign.hex}"),
        ])
        session.flush()

        session.add(
            PublicationAttempt(
                workflow_run_id=wf_a_active_q,
                publisher_connection_id=conn_a,
                attempt_number=1,
                state="uploading",
                requested_by_subject="oidc|wf-admin-a",
            )
        )
        session.add_all([
            AutomationBatch(
                id=batch_cancel_id,
                organization_id=org_a,
                name="Cancel Batch",
                state="RUNNING",
                approval_policy="REVIEW_REQUIRED",
                settings={},
                requested_by_subject="oidc|wf-admin-a",
                idempotency_key=f"bc-{batch_cancel_id.hex}",
            ),
            AutomationBatch(
                id=batch_orphan_id,
                organization_id=org_a,
                name="Cancelled Batch",
                state="CANCELLED",
                approval_policy="REVIEW_REQUIRED",
                settings={},
                requested_by_subject="oidc|wf-admin-a",
                idempotency_key=f"bo-{batch_orphan_id.hex}",
            ),
            AutomationBatch(
                id=batch_sched_id,
                organization_id=org_a,
                name="Schedule Batch",
                state="RUNNING",
                approval_policy="REVIEW_REQUIRED",
                settings={},
                requested_by_subject="oidc|wf-admin-a",
                idempotency_key=f"bs-{batch_sched_id.hex}",
            ),
        ])
        session.flush()
        session.add_all([
            # Job inside batch_cancel_id pointing to cross-tenant wf_b_foreign + wf_a_approved
            AutomationJob(
                id=uuid.uuid4(),
                batch_id=batch_cancel_id,
                position=1,
                title="Foreign target",
                state="RUNNING",
                source_payload={},
                production_run_id=str(wf_b_foreign),
                attempt=1,
                max_attempts=3,
                thumbnail_urls=[],
                auto_publish_policy="REVIEW_REQUIRED",
            ),
            AutomationJob(
                id=uuid.uuid4(),
                batch_id=batch_cancel_id,
                position=2,
                title="Approved target",
                state="RUNNING",
                source_payload={},
                production_run_id=str(wf_a_approved),
                attempt=1,
                max_attempts=3,
                thumbnail_urls=[],
                auto_publish_policy="REVIEW_REQUIRED",
            ),
            # Cancelled batch job referencing publishing + foreign B + queued A
            AutomationJob(
                id=uuid.uuid4(),
                batch_id=batch_orphan_id,
                position=1,
                title="Orphan Publishing",
                state="CANCELLED",
                source_payload={},
                production_run_id=str(wf_a_publishing),
                attempt=1,
                max_attempts=3,
                thumbnail_urls=[],
                auto_publish_policy="REVIEW_REQUIRED",
            ),
            AutomationJob(
                id=uuid.uuid4(),
                batch_id=batch_orphan_id,
                position=2,
                title="Orphan Foreign",
                state="CANCELLED",
                source_payload={},
                production_run_id=str(wf_b_foreign),
                attempt=1,
                max_attempts=3,
                thumbnail_urls=[],
                auto_publish_policy="REVIEW_REQUIRED",
            ),
            AutomationJob(
                id=job_sched_id,
                batch_id=batch_sched_id,
                position=1,
                title="Schedule job",
                state="COMPLETED",
                source_payload={},
                production_run_id=None,
                attempt=1,
                max_attempts=3,
                thumbnail_urls=[],
                auto_publish_policy="REVIEW_REQUIRED",
            ),
        ])
        session.commit()

    app, active_identity = _make_app(engine)
    client = TestClient(app)

    # 1. cancel_automation_batch never touches Org B workflow or Org A APPROVED workflow
    r_cancel = client.post(f"/organizations/{org_a}/automation-batches/{batch_cancel_id}/cancel")
    assert r_cancel.status_code == 200, r_cancel.text

    # 2. cleanup-orphaned-workflows cancels wf_a_queued, but spares PUBLISHING, APPROVED, active-attempt QUEUED, and Org B
    r_clean = client.post(f"/organizations/{org_a}/automation-batches/cleanup-orphaned-workflows?include_all_queued=true")
    assert r_clean.status_code == 200, r_clean.text
    assert r_clean.json()["workflow_run_ids"] == [str(wf_a_queued)]

    with Session(engine) as db:
        assert db.get(WorkflowRun, wf_a_queued).state == "CANCELED"
        assert db.get(WorkflowRun, wf_a_publishing).state == "PUBLISHING"
        assert db.get(WorkflowRun, wf_a_approved).state == "APPROVED"
        assert db.get(WorkflowRun, wf_a_active_q).state == "QUEUED"
        assert db.get(WorkflowRun, wf_b_foreign).state == "QUEUED"

    # 3. schedule_automation_job requires PUBLISH_APPROVE for AUTO_APPROVE and enforces YouTube only
    active_identity["value"] = VerifiedIdentity("oidc|wf-service-a", "wfs@example.com", "WF Service A")
    r_no_perm = client.post(
        f"/organizations/{org_a}/automation-batches/{batch_sched_id}/jobs/{job_sched_id}/schedule",
        json={"schedule_platform": "YOUTUBE", "auto_publish_policy": "AUTO_APPROVE"},
    )
    assert r_no_perm.status_code == 403, r_no_perm.text

    active_identity["value"] = VerifiedIdentity("oidc|wf-admin-a", "wfa@example.com", "WF Admin A")
    r_tiktok = client.post(
        f"/organizations/{org_a}/automation-batches/{batch_sched_id}/jobs/{job_sched_id}/schedule",
        json={"schedule_platform": "TIKTOK", "auto_publish_policy": "AUTO_APPROVE"},
    )
    assert r_tiktok.status_code == 422, r_tiktok.text

    r_ok_sched = client.post(
        f"/organizations/{org_a}/automation-batches/{batch_sched_id}/jobs/{job_sched_id}/schedule",
        json={"schedule_platform": "YOUTUBE", "auto_publish_policy": "AUTO_APPROVE"},
    )
    assert r_ok_sched.status_code == 200, r_ok_sched.text
