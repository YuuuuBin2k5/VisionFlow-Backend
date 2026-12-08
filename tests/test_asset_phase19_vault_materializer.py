from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
import requests


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "scripts" / "materialize_asset_benchmark_secrets.py"
SPEC = importlib.util.spec_from_file_location("phase19_vault_materializer", MODULE_PATH)
assert SPEC and SPEC.loader
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


class _Response:
    def __init__(self, status_code: int, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class _Session:
    def __init__(self, *, token_status: int = 200):
        self.token_status = token_status
        self.calls = []

    def post(self, url, *, data, timeout):
        self.calls.append(("POST", url, data, timeout))
        return _Response(self.token_status, {"access_token": "short-lived-worker-token"})

    def get(self, url, *, headers, timeout):
        self.calls.append(("GET", url, headers, timeout))
        provider = url.rsplit("/", 2)[-2]
        return _Response(200, [{"provider": provider, "priority": 1, "secret": f"{provider}-secret"}])


class _TransientTokenSession(_Session):
    def __init__(self):
        super().__init__()
        self.attempts = 0

    def post(self, url, *, data, timeout):
        self.attempts += 1
        if self.attempts < 3:
            raise requests.ReadTimeout("cold start")
        return super().post(url, data=data, timeout=timeout)


SETTINGS = {
    "VISIONFLOW_CONTROL_PLANE_URL": "https://control.example/api/v1",
    "VISIONFLOW_WORKER_CLIENT_ID": "worker-id",
    "VISIONFLOW_WORKER_CLIENT_SECRET": "worker-client-secret",
    "VISIONFLOW_AUTH_AUDIENCE": "visionflow-control-plane",
}


def test_materializer_resolves_both_providers_and_writes_exclusive_files(tmp_path):
    client = _Session()
    outputs = {"pexels": tmp_path / "pexels", "pixabay": tmp_path / "pixabay"}

    module.materialize(
        organization_id="2938afc1-d899-4a8d-8c80-fd7ba023b8a3",
        outputs=outputs,
        settings=SETTINGS,
        session=client,
    )

    assert outputs["pexels"].read_text(encoding="utf-8") == "pexels-secret"
    assert outputs["pixabay"].read_text(encoding="utf-8") == "pixabay-secret"
    assert [call[0] for call in client.calls] == ["POST", "GET", "GET"]
    assert all("secret" not in str(call[1]) for call in client.calls)

    with pytest.raises(FileExistsError):
        module.materialize(
            organization_id="2938afc1-d899-4a8d-8c80-fd7ba023b8a3",
            outputs=outputs,
            settings=SETTINGS,
            session=_Session(),
        )


def test_materializer_fails_closed_without_leaking_token_response():
    with pytest.raises(module.VaultMaterializationError, match="HTTP 401") as error:
        module.materialize(
            organization_id="2938afc1-d899-4a8d-8c80-fd7ba023b8a3",
            outputs={"pexels": Path("unused-a"), "pixabay": Path("unused-b")},
            settings=SETTINGS,
            session=_Session(token_status=401),
        )

    assert "worker-client-secret" not in str(error.value)
    assert "short-lived-worker-token" not in str(error.value)


def test_materializer_retries_transient_control_plane_timeout(monkeypatch, tmp_path):
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    client = _TransientTokenSession()

    module.materialize(
        organization_id="2938afc1-d899-4a8d-8c80-fd7ba023b8a3",
        outputs={"pexels": tmp_path / "pexels", "pixabay": tmp_path / "pixabay"},
        settings=SETTINGS,
        session=client,
    )

    assert client.attempts == 3


def test_local_worker_identity_precedes_control_plane_dev_fallback():
    source = MODULE_PATH.read_text(encoding="utf-8")

    assert source.index('ROOT / "worker" / ".env"') < source.index(
        'ROOT / "services" / "control-plane" / ".env"'
    )
