from __future__ import annotations

import base64
import os
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.core.config import ConfigurationError


@dataclass(frozen=True)
class YouTubePublisherSettings:
    client_id: str
    client_secret: str
    redirect_uri: str
    oauth_state_key: bytes

    @classmethod
    def from_env(cls) -> "YouTubePublisherSettings":
        client_id = (
            os.getenv("VISIONFLOW_YOUTUBE_CLIENT_ID", "").strip()
            or os.getenv("YOUTUBE_CLIENT_ID", "").strip()
        )
        client_secret = (
            os.getenv("VISIONFLOW_YOUTUBE_CLIENT_SECRET", "").strip()
            or os.getenv("YOUTUBE_CLIENT_SECRET", "").strip()
        )
        redirect_uri = (
            os.getenv("VISIONFLOW_YOUTUBE_REDIRECT_URI", "").strip()
            or os.getenv("YOUTUBE_REDIRECT_URI", "").strip()
        )
        oauth_state_key = (
            os.getenv("VISIONFLOW_YOUTUBE_OAUTH_STATE_KEY", "").strip()
            or os.getenv("YOUTUBE_OAUTH_STATE_KEY", "").strip()
        )

        if not client_id:
            raise ConfigurationError("VISIONFLOW_YOUTUBE_CLIENT_ID is required")
        if not client_secret:
            raise ConfigurationError("VISIONFLOW_YOUTUBE_CLIENT_SECRET or YOUTUBE_CLIENT_SECRET is required")
        parsed_redirect = urlsplit(redirect_uri)
        if parsed_redirect.scheme != "https" or not parsed_redirect.netloc:
            raise ConfigurationError("VISIONFLOW_YOUTUBE_REDIRECT_URI must use HTTPS")
        if not oauth_state_key:
            raise ConfigurationError("VISIONFLOW_YOUTUBE_OAUTH_STATE_KEY is required")
        try:
            key = base64.urlsafe_b64decode(oauth_state_key + "===")
        except Exception as exc:
            raise ConfigurationError("VISIONFLOW_YOUTUBE_OAUTH_STATE_KEY must be base64url") from exc
        if len(key) < 32:
            raise ConfigurationError("VISIONFLOW_YOUTUBE_OAUTH_STATE_KEY must decode to at least 32 bytes")
        return cls(client_id, client_secret, redirect_uri, key)
