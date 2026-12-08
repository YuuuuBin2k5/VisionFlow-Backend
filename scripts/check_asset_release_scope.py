"""Classify Asset Intelligence release files and block unsafe staged scope."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
from typing import Iterable


EXCLUDED_RUNTIME_FILES = {
    "logs/render_worker.log",
    "scripts/pilot_production_report.json",
}

EXACT_RELEASE_FILES = {
    ".gitignore",
    ".github/workflows/visionflow-asset-benchmark.yml",
    "requirements-asset-benchmark.txt",
    "production/asset_resolver.py",
    "production/channel_profile.py",
    "production/orchestrator.py",
    "production/provider_quota.py",
    "production/config/asset_resolver_v2.yaml",
    "production/license_gate.py",
    "production/segment_intelligence.py",
    "production/stock_pipeline.py",
    "production/visual_sequence_optimizer.py",
    "production/visual_verifier.py",
    "scripts/asset_feedback_cli.py",
    "scripts/benchmark_asset_resolver_v2.py",
    "scripts/check_asset_benchmark_workflow.py",
    "scripts/check_asset_canary_readiness.py",
    "scripts/download_and_sync_audio.py",
    "scripts/materialize_asset_benchmark_secrets.py",
    "scripts/preflight_asset_phase8.py",
    "scripts/run_asset_benchmark_local.ps1",
    "scripts/security-scan.ps1",
    "scripts/validate_asset_benchmark_packet.py",
    "tests/test_phase4_visual_asset_resolver.py",
}

RELEASE_PREFIXES = (
    "deploy/asset-benchmark/",
    "docs/asset-intelligence-",
    "production/asset_benchmark.py",
    "production/asset_feedback.py",
    "production/asset_library.py",
    "scripts/check_asset_release_scope.py",
    "tests/test_asset_",
)


def classify(paths: Iterable[str], *, staged: bool) -> dict[str, object]:
    normalized = sorted({path.replace("\\", "/") for path in paths if path})
    excluded = [path for path in normalized if path in EXCLUDED_RUNTIME_FILES]
    release = [path for path in normalized if _is_release_file(path)]
    unexpected = [path for path in normalized if path not in excluded and path not in release]
    blockers = list(unexpected)
    if staged:
        blockers.extend(excluded)
    return {
        "status": "PASS" if not blockers else "BLOCKED",
        "mode": "staged" if staged else "working_tree",
        "release_files": release,
        "excluded_runtime_files": excluded,
        "unexpected_files": unexpected,
        "blockers": blockers,
    }


def git_paths(repo: Path, *, staged: bool) -> list[str]:
    if staged:
        command = ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMRT"]
        return _lines(subprocess.run(command, cwd=repo, check=True, capture_output=True, text=True).stdout)
    output = subprocess.run(
        ["git", "status", "--porcelain=v1"], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout
    return [line[3:] for line in output.splitlines() if len(line) > 3]


def _is_release_file(path: str) -> bool:
    return path in EXACT_RELEASE_FILES or any(path.startswith(prefix) for prefix in RELEASE_PREFIXES)


def _lines(value: str) -> list[str]:
    return [line.strip() for line in value.splitlines() if line.strip()]


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate VisionFlow Asset Intelligence release scope")
    parser.add_argument("--staged", action="store_true", help="Block runtime exclusions when they are staged")
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    result = classify(git_paths(args.repo, staged=args.staged), staged=args.staged)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "PASS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
