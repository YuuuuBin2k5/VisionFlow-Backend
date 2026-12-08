"""Verify the exact YouTube resource before recording a Production publication."""

from dataclasses import dataclass
import re


class YouTubePublicationUnverified(RuntimeError):
    """The provider has not confirmed the expected publication."""

    def __init__(self, message: str, *, reason: str = "UPLOAD_RECONCILIATION_REQUIRED"):
        super().__init__(message)
        self.reason = reason


YOUTUBE_PROCESSING = "YOUTUBE_PROCESSING"
YOUTUBE_PROCESSING_FAILED = "YOUTUBE_PROCESSING_FAILED"


@dataclass(frozen=True)
class YouTubePublicationEvidence:
    channel_id: str
    processing_status: str
    privacy_status: str


def verify_youtube_publication(
    http, *, access_token: str, video_id: str, channel_id: str, privacy_status: str,
) -> YouTubePublicationEvidence:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", video_id):
        raise ValueError("Invalid YouTube video ID")
    try:
        response = http.get(
            "https://www.googleapis.com/youtube/v3/videos",
            params={"part": "snippet,status,processingDetails", "id": video_id},
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=(5, 15), allow_redirects=False,
        )
        if response.status_code != 200:
            raise YouTubePublicationUnverified("YouTube verification unavailable")
        items = response.json()["items"]
        video = items[0]
        if len(items) != 1 or video["id"] != video_id or video["snippet"]["channelId"] != channel_id:
            raise YouTubePublicationUnverified("YouTube video or channel does not match the request")
        processing = video["processingDetails"]["processingStatus"]
        visibility = video["status"]["privacyStatus"]
        if not isinstance(processing, str) or not isinstance(visibility, str):
            raise YouTubePublicationUnverified("YouTube status fields are unavailable")
    except YouTubePublicationUnverified:
        raise
    except (ValueError, TypeError, KeyError, IndexError, OSError):
        raise YouTubePublicationUnverified("YouTube verification response unavailable") from None
    if processing in {"failed", "terminated"}:
        raise YouTubePublicationUnverified("YouTube stopped processing the upload", reason=YOUTUBE_PROCESSING_FAILED)
    if processing == "processing" and visibility == privacy_status:
        raise YouTubePublicationUnverified("YouTube is processing the upload", reason=YOUTUBE_PROCESSING)
    if processing != "succeeded" or visibility != privacy_status:
        raise YouTubePublicationUnverified("YouTube processing or visibility has not been confirmed")
    return YouTubePublicationEvidence(channel_id, processing, visibility)
