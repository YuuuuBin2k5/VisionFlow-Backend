from __future__ import annotations

import json

from production.provider_quota import record_provider_quota


def test_quota_telemetry_records_only_redacted_headers(monkeypatch, tmp_path):
    path = tmp_path / "quota.json"
    monkeypatch.setenv("VISIONFLOW_PROVIDER_QUOTA_PATH", str(path))

    record_provider_quota("pexels", 200, {
        "X-Ratelimit-Limit": "20000",
        "X-Ratelimit-Remaining": "19950",
        "X-Ratelimit-Reset": "1798761600",
        "Authorization": "must-not-be-written",
    })

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == "provider-quota-telemetry-v1"
    assert payload["providers"]["pexels"]["remaining"] == 19950
    assert "must-not-be-written" not in path.read_text(encoding="utf-8")
    assert "Authorization" not in path.read_text(encoding="utf-8")


def test_429_preserves_last_successful_quota_snapshot(monkeypatch, tmp_path):
    path = tmp_path / "quota.json"
    monkeypatch.setenv("VISIONFLOW_PROVIDER_QUOTA_PATH", str(path))
    record_provider_quota("pexels", 200, {
        "X-Ratelimit-Limit": "20000",
        "X-Ratelimit-Remaining": "42",
        "X-Ratelimit-Reset": "1798761600",
    })

    record_provider_quota("pexels", 429, {})

    quota = json.loads(path.read_text(encoding="utf-8"))["providers"]["pexels"]
    assert quota["last_status"] == 429
    assert quota["remaining"] == 42
    assert quota["reset_epoch"] == 1798761600
