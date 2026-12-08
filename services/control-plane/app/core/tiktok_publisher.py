from __future__ import annotations

import base64
import os
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.core.config import ConfigurationError


@dataclass(frozen=True)
class TikTokPublisherSettings:
    """Cấu hình cho TikTok Content Posting API (Cách 1 chính ngạch)."""
    client_key: str
    client_secret: str
    redirect_uri: str
    oauth_state_key: bytes

    @classmethod
    def from_env(cls) -> "TikTokPublisherSettings":
        client_key = (
            os.getenv("VISIONFLOW_TIKTOK_CLIENT_KEY", "").strip()
            or os.getenv("TIKTOK_CLIENT_KEY", "").strip()
        )
        client_secret = (
            os.getenv("VISIONFLOW_TIKTOK_CLIENT_SECRET", "").strip()
            or os.getenv("TIKTOK_CLIENT_SECRET", "").strip()
        )
        redirect_uri = (
            os.getenv("VISIONFLOW_TIKTOK_REDIRECT_URI", "").strip()
            or os.getenv("TIKTOK_REDIRECT_URI", "").strip()
        )
        oauth_state_key = (
            os.getenv("VISIONFLOW_TIKTOK_OAUTH_STATE_KEY", "").strip()
            or os.getenv("TIKTOK_OAUTH_STATE_KEY", "").strip()
        )

        if not client_key:
            raise ConfigurationError("VISIONFLOW_TIKTOK_CLIENT_KEY or TIKTOK_CLIENT_KEY is required")
        if not client_secret:
            raise ConfigurationError("VISIONFLOW_TIKTOK_CLIENT_SECRET or TIKTOK_CLIENT_SECRET is required")

        parsed_redirect = urlsplit(redirect_uri)
        if parsed_redirect.scheme != "https" or not parsed_redirect.netloc:
            raise ConfigurationError("VISIONFLOW_TIKTOK_REDIRECT_URI must use HTTPS")

        if not oauth_state_key:
            raise ConfigurationError("VISIONFLOW_TIKTOK_OAUTH_STATE_KEY is required")
        try:
            key = base64.urlsafe_b64decode(oauth_state_key + "===")
        except Exception as exc:
            raise ConfigurationError("VISIONFLOW_TIKTOK_OAUTH_STATE_KEY must be base64url") from exc
        if len(key) < 32:
            raise ConfigurationError("VISIONFLOW_TIKTOK_OAUTH_STATE_KEY must decode to at least 32 bytes")

        return cls(client_key, client_secret, redirect_uri, key)
