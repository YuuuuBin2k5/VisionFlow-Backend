from scripts.check_asset_release_scope import classify


def test_phase11_working_tree_reports_runtime_files_without_blocking_selective_release():
    result = classify([
        "production/asset_resolver.py",
        "logs/render_worker.log",
        "scripts/pilot_production_report.json",
    ], staged=False)
    assert result["status"] == "PASS"
    assert result["release_files"] == ["production/asset_resolver.py"]
    assert result["excluded_runtime_files"] == [
        "logs/render_worker.log", "scripts/pilot_production_report.json",
    ]


def test_phase11_staged_scope_blocks_runtime_outputs():
    result = classify(["production/asset_resolver.py", "logs/render_worker.log"], staged=True)
    assert result["status"] == "BLOCKED"
    assert result["blockers"] == ["logs/render_worker.log"]


def test_phase11_blocks_unexpected_files_in_every_mode():
    result = classify(["production/asset_resolver.py", "tmp/random-output.bin"], staged=False)
    assert result["status"] == "BLOCKED"
    assert result["unexpected_files"] == ["tmp/random-output.bin"]


def test_phase11_accepts_all_release_prefixes():
    result = classify([
        "docs/asset-intelligence-phase11-release.md",
        "production/asset_feedback.py",
        "scripts/check_asset_release_scope.py",
        "tests/test_asset_phase11_release_scope.py",
    ], staged=True)
    assert result["status"] == "PASS"


def test_phase11_accepts_local_benchmark_runtime_files():
    result = classify([
        "deploy/asset-benchmark/Dockerfile",
        "deploy/asset-benchmark/compose.yaml",
        "deploy/asset-benchmark/run-benchmark.sh",
        "scripts/materialize_asset_benchmark_secrets.py",
        "scripts/run_asset_benchmark_local.ps1",
    ], staged=False)

    assert result["status"] == "PASS"
