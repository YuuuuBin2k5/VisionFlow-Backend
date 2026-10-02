"""Static release policy for the privileged Asset Resolver benchmark workflow."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
from typing import Any

import yaml


ALLOWED_SECRET_STEPS = {
    "Verify benchmark secrets",
    "Run Phase 8 preflight",
    "Run Legacy versus V2 blind benchmark",
}
EXPECTED_UPLOADS = {
    "asset-benchmark-blind-review": {
        "reports/asset-phase9/asset_benchmark.json",
        "reports/asset-phase9/asset_benchmark.csv",
    },
    "asset-benchmark-private-metadata": {
        "reports/asset-phase9/asset_benchmark.metadata.json",
        "reports/asset-phase9/preflight.json",
        "reports/asset-phase9/python-version.txt",
        "reports/asset-phase9/python-packages.txt",
    },
}
OBJECT_STORAGE_LITERAL = re.compile(
    r"(?i)(?:aws_access_key_id|aws_secret_access_key|VISIONFLOW_OBJECT_STORE_ACCESS_KEY_ID|"
    r"VISIONFLOW_OBJECT_STORE_SECRET_ACCESS_KEY)[\"']?\s*(?:=|:|,)\s*[\"'][a-f0-9]{32,64}[\"']"
)


def validate_workflow(payload: dict[str, Any]) -> list[str]:
    blockers: list[str] = []
    triggers = payload.get("on") or {}
    if set(triggers) != {"workflow_dispatch"}:
        blockers.append("WORKFLOW_MUST_BE_MANUAL_ONLY")
    if payload.get("permissions") != {"contents": "read"}:
        blockers.append("WORKFLOW_PERMISSIONS_NOT_READ_ONLY")
    jobs = payload.get("jobs") or {}
    if set(jobs) != {"benchmark"}:
        blockers.append("UNEXPECTED_WORKFLOW_JOBS")
        return blockers
    job = jobs["benchmark"]
    if job.get("if") != "${{ inputs.confirmed == 'BENCHMARK' }}":
        blockers.append("BENCHMARK_CONFIRMATION_GUARD_MISSING")
    if _contains_secret_reference(job.get("env") or {}):
        blockers.append("JOB_SCOPE_SECRET_FORBIDDEN")

    uploads: dict[str, set[str]] = {}
    bundle_validator_found = False
    for step in job.get("steps") or []:
        name = str(step.get("name") or "")
        if _contains_secret_reference(step) and name not in ALLOWED_SECRET_STEPS:
            blockers.append(f"SECRET_SCOPE_FORBIDDEN:{name or 'unnamed'}")
        action = str(step.get("uses") or "")
        if action and not re.fullmatch(r"[^@]+@[a-f0-9]{40}", action):
            blockers.append(f"ACTION_NOT_SHA_PINNED:{name or action}")
        command = str(step.get("run") or "").lower()
        if name == "Validate benchmark packet":
            required_inputs = {
                "scripts/validate_asset_benchmark_packet.py",
                "reports/asset-phase9/asset_benchmark.metadata.json",
                "reports/asset-phase9/asset_benchmark.json",
                "reports/asset-phase9/asset_benchmark.csv",
            }
            bundle_validator_found = all(item in command for item in required_inputs)
        if re.search(r"\b(publish|publisher|render|consumer)\b", command):
            blockers.append(f"SIDE_EFFECT_COMMAND_FORBIDDEN:{name or 'unnamed'}")
        if action.startswith("actions/upload-artifact@"):
            config = step.get("with") or {}
            paths = {line.strip() for line in str(config.get("path") or "").splitlines() if line.strip()}
            uploads[str(config.get("name") or "")] = paths
    if uploads != EXPECTED_UPLOADS:
        blockers.append("ARTIFACT_BOUNDARY_INVALID")
    if not bundle_validator_found:
        blockers.append("BUNDLE_VALIDATION_COMMAND_INVALID")
    return list(dict.fromkeys(blockers))


def validate_no_literal_object_storage_credentials(text: str) -> list[str]:
    return ["OBJECT_STORAGE_LITERAL_CREDENTIAL"] if OBJECT_STORAGE_LITERAL.search(text) else []


def load_workflow(path: Path) -> dict[str, Any]:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def _contains_secret_reference(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_contains_secret_reference(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_secret_reference(item) for item in value)
    return "${{ secrets." in str(value)


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate Asset Resolver benchmark release policy")
    parser.add_argument("--workflow", type=Path, default=Path(".github/workflows/visionflow-asset-benchmark.yml"))
    parser.add_argument("--legacy-script", type=Path, default=Path("scripts/download_and_sync_audio.py"))
    args = parser.parse_args()
    blockers = validate_workflow(load_workflow(args.workflow))
    blockers += validate_no_literal_object_storage_credentials(args.legacy_script.read_text(encoding="utf-8"))
    result = {"status": "PASS" if not blockers else "BLOCKED", "blockers": blockers}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if not blockers else 2


if __name__ == "__main__":
    raise SystemExit(main())
