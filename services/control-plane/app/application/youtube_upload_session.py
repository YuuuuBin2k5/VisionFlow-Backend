"""Validate and query an existing resumable upload session without sending media."""

import re
from urllib.parse import urlsplit

from app.application.youtube_publication_verification import YouTubePublicationUnverified

UPLOAD_SESSION_STEP = "youtube_upload_session"
UPLOAD_SESSION_EXPIRED = "UPLOAD_SESSION_EXPIRED"


class YouTubeUploadSessionExpired(YouTubePublicationUnverified):
    """The saved URI is gone. This provides no proof about the video result."""


def validate_upload_session_url(url: str) -> None:
    parsed = urlsplit(url)
    if (not re.fullmatch(r"[\x21-\x7e]{1,4096}", url) or "\\" in url or parsed.scheme != "https"
            or parsed.netloc not in {"www.googleapis.com", "youtube.googleapis.com", "upload.youtube.com"}
            or not parsed.query or parsed.fragment):
        raise ValueError("Invalid YouTube upload session origin")


def query_upload_video_id(http, *, url: str, access_token: str, byte_size: int) -> str:
    validate_upload_session_url(url)
    try:
        response = http.put(
            url, headers={"Authorization": f"Bearer {access_token}", "Content-Length": "0",
                          "Content-Range": f"bytes */{byte_size}"},
            data=b"", timeout=(5, 15), allow_redirects=False,
        )
        if response.status_code == 404:
            raise YouTubeUploadSessionExpired("Saved YouTube upload session expired")
        result = response.json() if response.status_code in {200, 201} else {}
        video_id = result.get("id") if isinstance(result, dict) else None
    except (ValueError, OSError):
        raise YouTubePublicationUnverified("Upload session status unavailable") from None
    if not isinstance(video_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", video_id):
        raise YouTubePublicationUnverified("Upload session did not confirm a video ID")
    return video_id
