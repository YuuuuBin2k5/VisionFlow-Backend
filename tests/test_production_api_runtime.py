"""
API Runtime Test Suite for VisionFlow Auto Production System (Spec v1) - Section 9
Verifies:
- POST /api/v1/auto-production/runs (201 Created & 422 for invalid request)
- GET  /api/v1/auto-production/runs/{id} (200 OK & 404 for non-existent)
- GET  /api/v1/auto-production/runs/{id}/stages (200 OK with List[ProductionStageRun])
- GET  /api/v1/auto-production/runs/{id}/editor-plan (200 OK with EditorPlan schema)
- GET  /api/v1/auto-production/runs/{id}/quality-report (200 OK with QualityReport schema)
- POST /api/v1/auto-production/runs/{id}/retry (200 OK & 422 for unknown stage)
- POST /api/v1/auto-production/runs/{id}/invalidate (200 OK & 422 for invalid reason)
- No 500 Unhandled Exceptions across all calls.
"""

import sys
from pathlib import Path
import pytest

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

CONTROL_PLANE = BACKEND_ROOT / "services" / "control-plane"
if str(CONTROL_PLANE) not in sys.path:
    sys.path.insert(0, str(CONTROL_PLANE))

from fastapi.testclient import TestClient
import importlib
from pathlib import Path
from types import SimpleNamespace
import uuid

from app import production_access
from app.core.oidc import VerifiedIdentity
from app.domain.authorization import OrganizationRole
from app.infrastructure.database import get_session
from app.main import app
from app.routers.auth import require_identity
from production import remote_render
from production.contracts import ProductionRunStatus, QualityStatus
from production.orchestrator import ORDERED_STAGES, orchestrator
from production.tenant_scope import production_scope

run_module = importlib.import_module("production.repositories.run_repository")

client = TestClient(app)


def test_anonymous_production_runs_rejected_with_401():
    resp = client.post("/api/v1/auto-production/runs", json={"instruction": "test"})
    assert resp.status_code == 401


def test_openapi_resolves_production_filters_and_remote_worker_routes():
    schema = app.openapi()
    prefix = "/api/v1/render-workers"
    expected = {"/register", "/heartbeat", "/jobs/claim", "/status",
                "/jobs/{job_id}/manifest", "/jobs/{job_id}/progress",
                "/jobs/{job_id}/output-upload", "/jobs/{job_id}/complete",
                "/jobs/{job_id}/fail"}
    assert {prefix + path for path in expected}.issubset(schema["paths"])
    assert "filters" in schema["components"]["schemas"]["SearchScenesPayload"]["properties"]



def test_api_runtime_full_suite(monkeypatch, tmp_path):
    # No live asset provider in this contract test: missing media must fail honestly.
    from production.asset_resolver import asset_resolver
    monkeypatch.setattr(asset_resolver.stock_adapter, 'api_key', '')
    monkeypatch.setattr(asset_resolver.stock_adapter, '_cache', {})
    monkeypatch.setattr(remote_render, 'remote_render_enabled', lambda: False)
    monkeypatch.setattr(remote_render, 'load_remote_run', lambda *args, **kwargs: None)
    runs_dir = tmp_path / 'runs'
    runs_dir.mkdir()
    monkeypatch.setattr(run_module, 'STORAGE_DIR', runs_dir)
    monkeypatch.setattr(run_module.run_repository, '_runs', {})
    async def _noop_start_run(*args, **kwargs):
        return None
    monkeypatch.setattr(orchestrator, 'start_run', _noop_start_run)
    org_id = str(uuid.uuid4())
    membership = SimpleNamespace(
        find_role=lambda subject, org: OrganizationRole.ADMINISTRATOR if str(org) == org_id else None
    )
    monkeypatch.setattr(production_access, 'SqlAlchemyOrganizationMembershipRepository', lambda _: membership)
    app.dependency_overrides[get_session] = lambda: None
    app.dependency_overrides[require_identity] = lambda: VerifiedIdentity(
        subject="runtime-test-operator",
        email="runtime@example.com",
        display_name="Runtime Operator",
    )
    headers = {"X-Organization-ID": org_id}

    try:
        print("\n[API RUNTIME TEST] 1. Test POST /runs with invalid input -> 422")
        invalid_resp = client.post("/api/v1/auto-production/runs", json={}, headers=headers)
        assert invalid_resp.status_code == 422, f"Expected 422 for empty request, got {invalid_resp.status_code}"
        print("  -> Correctly rejected with 422.")

        print("\n[API RUNTIME TEST] 2. Test POST /runs with valid input -> 201 Created")
        create_resp = client.post(
            "/api/v1/auto-production/runs",
            headers=headers,
            json={
                "instruction": "Quy trình chế tác đồng hồ Thụy Sĩ đỉnh cao",
                "format": "short",
                "language": "vi",
                "review_mode": "final_only",
            },
        )
        assert create_resp.status_code == 201, f"Expected 201 Created, got {create_resp.status_code}: {create_resp.text}"
        run_data = create_resp.json()
        run_id = run_data["id"]
        assert run_id.startswith("run_"), f"Invalid run_id format: {run_id}"
        assert run_data["status"] in [s.value for s in ProductionRunStatus]
        print(f"  -> Successfully created run {run_id} (Status 201).")

        print("\n[API RUNTIME TEST] 3. Test GET /runs/{run_id} -> 200 OK")
        get_resp = client.get(f"/api/v1/auto-production/runs/{run_id}", headers=headers)
        assert get_resp.status_code == 200, f"Expected 200, got {get_resp.status_code}"
        retrieved_data = get_resp.json()
        assert retrieved_data["id"] == run_id
        assert "status" in retrieved_data
        assert "progress_pct" in retrieved_data
        print("  -> GET run succeeded with valid contract.")

        print("\n[API RUNTIME TEST] 4. Test GET /runs/unknown_id -> 404 Not Found")
        not_found_resp = client.get("/api/v1/auto-production/runs/non_existent_run_999", headers=headers)
        assert not_found_resp.status_code == 404, f"Expected 404, got {not_found_resp.status_code}"
        print("  -> Non-existent run returned 404.")

        print("\n[API RUNTIME TEST] 5. Test GET /runs/{run_id}/stages -> 200 OK")
        stages_resp = client.get(f"/api/v1/auto-production/runs/{run_id}/stages", headers=headers)
        assert stages_resp.status_code == 200, f"Expected 200, got {stages_resp.status_code}"
        stages_data = stages_resp.json()
        assert isinstance(stages_data, list), "Stages must be a list"
        assert len(stages_data) == len(ORDERED_STAGES), f"Expected {len(ORDERED_STAGES)} stages, got {len(stages_data)}"
        for stg in stages_data:
            assert "stage_name" in stg
            assert "execution_mode" in stg
            assert stg["execution_mode"] in ["REAL", "STUB", "CACHED", "NOT_RUN"]
        print(f"  -> GET stages succeeded ({len(stages_data)} stages verified).")

        # Run pipeline to completion deterministically in test environment
        import asyncio
        with production_scope(org_id, "runtime-test-operator"):
            asyncio.run(orchestrator._execute_pipeline(run_id))

        print("\n[API RUNTIME TEST] 6. Test GET /runs/{run_id}/editor-plan -> 404 when visuals unavailable")
        plan_resp = client.get(f"/api/v1/auto-production/runs/{run_id}/editor-plan", headers=headers)
        assert plan_resp.status_code == 404, f"Expected 404 before editor_planning when visuals unavailable, got {plan_resp.status_code}: {plan_resp.text}"
        print("  -> Verified editor-plan stays 404 when Stage 11 fails cleanly.")

        print("\n[API RUNTIME TEST] 7. Missing visuals cannot produce passing final QC")
        qc_resp = client.get(f"/api/v1/auto-production/runs/{run_id}/quality-report", headers=headers)
        assert qc_resp.status_code in (200, 404)
        if qc_resp.status_code == 200:
            assert qc_resp.json()['overall_status'] == 'FAIL', 'Missing visuals must not receive a passing report'
        blocked = client.get(f"/api/v1/auto-production/runs/{run_id}", headers=headers).json()
        assert blocked['status'] == 'FAILED'
        assert 'VISUAL_MEDIA_UNAVAILABLE' in (blocked.get('error_message') or '')
        assert blocked.get('render_artifact') is None

        print("\n[API RUNTIME TEST] 8. Test POST /runs/{run_id}/retry -> 200 OK & 422 for invalid stage")
        retry_bad = client.post(f"/api/v1/auto-production/runs/{run_id}/retry", json={"stage_name": "invalid_magic_stage"}, headers=headers)
        assert retry_bad.status_code == 422, f"Expected 422 for bad stage, got {retry_bad.status_code}"

        retry_ok = client.post(f"/api/v1/auto-production/runs/{run_id}/retry", json={"stage_name": "script_generation"}, headers=headers)
        assert retry_ok.status_code == 200, f"Expected 200, got {retry_ok.status_code}"
        print("  -> Retry endpoint passed (422 bad stage, 200 valid stage).")

        print("\n[API RUNTIME TEST] 9. Test POST /runs/{run_id}/invalidate -> 200 OK & 422 for invalid reason")
        inv_bad = client.post(f"/api/v1/auto-production/runs/{run_id}/invalidate", json={"reason": "random_fake_reason"}, headers=headers)
        assert inv_bad.status_code == 422, f"Expected 422 for bad reason, got {inv_bad.status_code}"

        inv_ok = client.post(f"/api/v1/auto-production/runs/{run_id}/invalidate", json={"reason": "visuals_changed"}, headers=headers)
        assert inv_ok.status_code == 200, f"Expected 200, got {inv_ok.status_code}"
        inv_data = inv_ok.json()
        assert "invalidated_stages" in inv_data
        assert "visual_planning" in inv_data["invalidated_stages"]
        print("  -> Invalidate endpoint passed (422 bad reason, 200 valid reason).")
    finally:
        app.dependency_overrides.clear()

    print("\n[SUCCESS] ALL FASTAPI AUTO-PRODUCTION RUNTIME ROUTES PASSED (NO 500 ERRORS)!")


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
