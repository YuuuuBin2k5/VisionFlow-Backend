"""Redacted provider quota telemetry for operational benchmark diagnostics."""
from __future__ import annotations

import json
import os
from pathlib import Path
import threading
from time import time
from typing import Mapping


SCHEMA_VERSION = "provider-quota-telemetry-v1"
_WRITE_LOCK = threading.Lock()


def record_provider_quota(provider: str, status_code: int, headers: Mapping[str, str]) -> None:
    """Persist only quota headers; credentials, URLs and response bodies are excluded."""
    raw_path = os.getenv("VISIONFLOW_PROVIDER_QUOTA_PATH", "").strip()
    if not raw_path:
        return
    path = Path(raw_path)
    with _WRITE_LOCK:
        payload = _load(path)
        providers = payload.setdefault("providers", {})
        previous = providers.get(provider, {}) if isinstance(providers.get(provider), dict) else {}
        quota = {
            "last_status": int(status_code),
            "observed_at_epoch": int(time()),
            "limit": _optional_int(headers.get("X-Ratelimit-Limit")),
            "remaining": _optional_int(headers.get("X-Ratelimit-Remaining")),
            "reset_epoch": _optional_int(headers.get("X-Ratelimit-Reset")),
            "retry_after_seconds": _optional_int(headers.get("Retry-After")),
        }
        # Pexels omits quota headers on 429. Preserve the last successful
        # snapshot while recording the new status instead of erasing evidence.
        for name in ("limit", "remaining", "reset_epoch"):
            if quota[name] is None:
                quota[name] = previous.get(name)
        providers[provider] = quota
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(f"{path.suffix}.tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, path)


def _load(path: Path) -> dict:
    if not path.exists():
        return {"schema_version": SCHEMA_VERSION, "providers": {}}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"schema_version": SCHEMA_VERSION, "providers": {}}
    if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
        return {"schema_version": SCHEMA_VERSION, "providers": {}}
    if not isinstance(payload.get("providers"), dict):
        payload["providers"] = {}
    return payload


def _optional_int(value: object) -> int | None:
    try:
        return int(str(value)) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None
