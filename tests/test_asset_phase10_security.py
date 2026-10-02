from pathlib import Path

from scripts.check_asset_benchmark_workflow import (
    load_workflow,
    validate_no_literal_object_storage_credentials,
    validate_workflow,
)


ROOT = Path(__file__).resolve().parents[1]


def test_phase10_repository_benchmark_workflow_passes_release_policy():
    workflow = load_workflow(ROOT / ".github/workflows/visionflow-asset-benchmark.yml")
    assert validate_workflow(workflow) == []


def test_phase10_repository_legacy_script_has_no_literal_object_storage_credentials():
    source = (ROOT / "scripts/download_and_sync_audio.py").read_text(encoding="utf-8")
    assert validate_no_literal_object_storage_credentials(source) == []


def test_phase10_rejects_automatic_trigger_job_secret_and_unpinned_action():
    workflow = load_workflow(ROOT / ".github/workflows/visionflow-asset-benchmark.yml")
    workflow["on"]["schedule"] = [{"cron": "* * * * *"}]
    workflow["jobs"]["benchmark"]["env"]["PEXELS_API_KEY"] = "${{ secrets.PEXELS_API_KEY }}"
    workflow["jobs"]["benchmark"]["steps"][0]["uses"] = "actions/checkout@v4"
    blockers = validate_workflow(workflow)
    assert "WORKFLOW_MUST_BE_MANUAL_ONLY" in blockers
    assert "JOB_SCOPE_SECRET_FORBIDDEN" in blockers
    assert any(item.startswith("ACTION_NOT_SHA_PINNED") for item in blockers)


def test_phase10_rejects_literal_object_storage_secret():
    assert validate_no_literal_object_storage_credentials(
        'aws_secret_access_key="' + ("a" * 64) + '"'
    ) == ["OBJECT_STORAGE_LITERAL_CREDENTIAL"]


def test_phase10_rejects_metadata_only_packet_validation():
    workflow = load_workflow(ROOT / ".github/workflows/visionflow-asset-benchmark.yml")
    validation = next(
        step
        for step in workflow["jobs"]["benchmark"]["steps"]
        if step.get("name") == "Validate benchmark packet"
    )
    validation["run"] = (
        "python scripts/validate_asset_benchmark_packet.py "
        "reports/asset-phase9/asset_benchmark.metadata.json"
    )

    assert "BUNDLE_VALIDATION_COMMAND_INVALID" in validate_workflow(workflow)
