from __future__ import annotations

from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "deploy" / "asset-benchmark" / "compose.yaml"
DOCKERFILE = ROOT / "deploy" / "asset-benchmark" / "Dockerfile"
ENTRYPOINT = ROOT / "deploy" / "asset-benchmark" / "run-benchmark.sh"
VALIDATOR = ROOT / "scripts" / "validate_asset_benchmark_packet.py"
BENCHMARK = ROOT / "scripts" / "benchmark_asset_resolver_v2.py"
LAUNCHER = ROOT / "scripts" / "run_asset_benchmark_local.ps1"
MATERIALIZER = ROOT / "scripts" / "materialize_asset_benchmark_secrets.py"


def test_phase19_compose_uses_secret_mounts_and_isolated_runtime():
    payload = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    assert set(payload["services"]) == {"benchmark"}
    service = payload["services"]["benchmark"]

    assert service["read_only"] is True
    assert service["cap_drop"] == ["ALL"]
    assert service["security_opt"] == ["no-new-privileges:true"]
    assert "ports" not in service
    assert "privileged" not in service
    assert set(service["secrets"]) == {"pexels_api_key", "pixabay_api_key"}
    assert "PEXELS_API_KEY" not in service.get("environment", {})
    assert "PIXABAY_API_KEY" not in service.get("environment", {})
    assert service["environment"]["VISIONFLOW_USE_DEV_REPOSITORIES"] == "1"
    assert service["environment"]["VISIONFLOW_ASSET_CACHE_PATH"] == "/cache/provider/asset_cache.json"
    assert service["environment"]["VISIONFLOW_STOCK_CACHE_PATH"] == "/cache/provider/stock_provider_cache.json"
    assert service["environment"]["VISIONFLOW_PROVIDER_QUOTA_PATH"] == (
        "/reports/${VISIONFLOW_BENCHMARK_RUN_ID}/provider_quota.json"
    )
    assert "asset_benchmark_provider_cache:/cache/provider" in service["volumes"]
    assert "/workspace/production/.runs_storage:uid=10001,gid=10001,mode=0700" in service["tmpfs"]
    assert "/workspace/production/.sources_storage:uid=10001,gid=10001,mode=0700" in service["tmpfs"]
    assert payload["secrets"] == {
        "pexels_api_key": {
            "file": "${VISIONFLOW_PEXELS_SECRET_FILE:?set by scripts/run_asset_benchmark_local.ps1}"
        },
        "pixabay_api_key": {
            "file": "${VISIONFLOW_PIXABAY_SECRET_FILE:?set by scripts/run_asset_benchmark_local.ps1}"
        },
    }
    assert all("docker.sock" not in volume for volume in service["volumes"])


def test_phase19_image_is_python312_cpu_only_and_non_root():
    text = DOCKERFILE.read_text(encoding="utf-8")

    assert text.startswith("FROM python:3.12-slim-bookworm")
    assert "https://download.pytorch.org/whl/cpu" in text
    assert "requirements-asset-benchmark.txt" in text
    assert "USER benchmark" in text
    assert text.count("--mount=type=cache,target=/root/.cache/pip") == 3
    assert "PIP_DEFAULT_TIMEOUT=120" in text
    assert "PIP_RETRIES=10" in text
    assert "PIP_NO_CACHE_DIR" not in text
    assert "COPY . " not in text
    assert "PEXELS_API_KEY" not in text
    assert "PIXABAY_API_KEY" not in text

    requirements = (ROOT / "requirements-asset-benchmark.txt").read_text(encoding="utf-8")
    assert "opencv-python-headless" in requirements
    assert "services/control-plane/requirements.txt" not in requirements


def test_phase19_entrypoint_is_fail_closed_and_validates_before_handoff():
    text = ENTRYPOINT.read_text(encoding="utf-8")
    preflight = text.index("preflight_asset_phase8.py")
    benchmark = text.index("benchmark_asset_resolver_v2.py")
    validation = text.index("validate_asset_benchmark_packet.py")

    assert "set -eu" in text
    assert preflight < benchmark < validation
    assert "Refusing to overwrite" in text
    assert "render" not in text.lower()
    assert "publish" not in text.lower()
    assert "cat /run/secrets/pexels_api_key" in text
    assert "cat /run/secrets/pixabay_api_key" in text


def test_phase19_validator_can_run_as_a_script_from_the_isolated_image():
    text = VALIDATOR.read_text(encoding="utf-8")

    assert "Path(__file__).resolve().parents[1]" in text
    assert "sys.path.insert(0, str(BACKEND_ROOT))" in text


def test_phase19_benchmark_fails_fast_on_provider_errors():
    text = BENCHMARK.read_text(encoding="utf-8")

    assert 'retrieval_errors = errors + diagnostics["provider_errors"]' in text
    assert "Benchmark retrieval blocked" in text


def test_phase19_launcher_resolves_vault_secrets_and_clears_owned_environment():
    text = LAUNCHER.read_text(encoding="utf-8")

    assert "materialize_asset_benchmark_secrets.py" in text
    assert "--organization-id" in text
    assert "New-RestrictedSecretDirectory" in text
    assert "Set-Acl -LiteralPath $path -AclObject $acl" in text
    assert "Remove-Item -LiteralPath $secretDirectory -Recurse -Force" in text
    assert "docker compose -f $composeFile run --rm benchmark" in text
    assert "SetEnvironmentVariable($name, $null, 'Process')" in text
    assert "PEXELS_API_KEY=" not in text
    assert "PIXABAY_API_KEY=" not in text


def test_phase19_materializer_never_logs_or_accepts_provider_secrets_on_cli():
    text = MATERIALIZER.read_text(encoding="utf-8")

    assert "/provider-credentials/{provider}/resolve" in text
    assert "client_credentials" in text
    assert "os.O_EXCL" in text
    assert "0o600" in text
    assert 'parser.add_argument("--pexels-output"' in text
    assert 'parser.add_argument("--pixabay-output"' in text
    assert 'parser.add_argument("--pexels-api-key"' not in text
    assert 'parser.add_argument("--pixabay-api-key"' not in text
