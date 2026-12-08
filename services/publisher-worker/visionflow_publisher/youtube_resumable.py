"""YouTube Data API resumable-upload adapter; no legacy browser or database access."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Protocol
from urllib.parse import urlsplit

from requests.exceptions import RequestException


class UploadOutcomeUnknown(RuntimeError):
    """Bytes may have been accepted. Resolve the existing attempt before retrying."""


class HttpResponse(Protocol):
    status_code: int
    headers: dict[str, str]
    def json(self) -> object: ...


class HttpClient(Protocol):
    def post(self, url: str, **kwargs: object) -> HttpResponse: ...
    def put(self, url: str, **kwargs: object) -> HttpResponse: ...


@dataclass(frozen=True)
class YouTubeUploadMetadata:
    title: str
    description: str
    tags: tuple[str, ...]
    privacy_status: str = "unlisted"
    publish_at_iso: str | None = None
    self_declared_made_for_kids: bool = False
    category_id: str = "28"  # Science & Technology (24 = Entertainment)
    default_language: str = "vi"
    embeddable: bool = True
    license: str = "youtube"


@dataclass(frozen=True)
class YouTubeUploadResult:
    video_id: str
    url: str


class YouTubeResumableUploader:
    """Upload a local final export through ``videos.insert`` resumable sessions."""

    _INIT_URL = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status"

    def __init__(self, http: HttpClient) -> None:
        self._http = http

    def upload(self, *, access_token: str, video_path: Path, metadata: YouTubeUploadMetadata,
               on_session=None) -> YouTubeUploadResult:
        if not access_token.strip():
            raise ValueError("access_token is required")
        if not video_path.is_file() or video_path.suffix.lower() not in {".mp4", ".mov", ".webm"}:
            raise ValueError("video_path must be a readable video export")

        snippet = {
            "title": metadata.title,
            "description": metadata.description,
            "tags": list(metadata.tags),
            "categoryId": metadata.category_id,
            "defaultLanguage": metadata.default_language,
            "defaultAudioLanguage": metadata.default_language,
        }

        status = {
            "selfDeclaredMadeForKids": metadata.self_declared_made_for_kids,
            "embeddable": metadata.embeddable,
            "license": metadata.license,
            "privacyStatus": "unlisted",  # Always force unlisted mode per user preference
        }

        body = {
            "snippet": snippet,
            "status": status,
        }
        size = video_path.stat().st_size
        init = self._http.post(self._INIT_URL, headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json; charset=UTF-8", "X-Upload-Content-Length": str(size), "X-Upload-Content-Type": "video/mp4"}, json=body, timeout=(5, 30))
        upload_url = init.headers.get("Location")
        if init.status_code not in {200, 201} or not upload_url:
            raise RuntimeError("YouTube resumable session could not be created")
        self._validate_url(upload_url)
        authorization = {"Authorization": f"Bearer {access_token}"}
        if on_session is not None:
            on_session(upload_url)
        try:
            with video_path.open("rb") as stream:
                completed = self._http.put(
                    upload_url, headers={**authorization, "Content-Length": str(size), "Content-Type": "video/mp4"},
                    data=stream, timeout=(10, 600), allow_redirects=False,
                )
        except RequestException:
            completed = None
        if completed is None or completed.status_code not in {200, 201}:
            completed = self._recover(upload_url, authorization, video_path, size, on_session)
        return self._read_result(completed)

    def resume(self, *, upload_url: str, access_token: str, video_path: Path, on_session) -> YouTubeUploadResult:
        self._validate_url(upload_url)
        return self._read_result(self._recover(
            upload_url, {"Authorization": f"Bearer {access_token}"}, video_path, video_path.stat().st_size, on_session,
        ))

    @staticmethod
    def _validate_url(upload_url: str) -> None:
        parsed = urlsplit(upload_url)
        if (not re.fullmatch(r"[\x21-\x7e]{1,4096}", upload_url) or "\\" in upload_url or parsed.scheme != "https"
                or parsed.netloc not in {"www.googleapis.com", "youtube.googleapis.com", "upload.youtube.com"}
                or parsed.fragment):
            raise RuntimeError("Unexpected YouTube resumable session origin")

    def _recover(self, upload_url, authorization, video_path, size, on_session) -> HttpResponse:
        try:
            response = self._http.put(
                upload_url, headers={**authorization, "Content-Length": "0", "Content-Range": f"bytes */{size}"},
                data=b"", timeout=(5, 30), allow_redirects=False,
            )
        except RequestException:
            raise UploadOutcomeUnknown("YouTube upload session could not be checked") from None
        if response.status_code == 308 and on_session is not None:
            return self._resume_transfer(upload_url, authorization, video_path, size, response, on_session)
        return response

    @staticmethod
    def _read_result(completed: HttpResponse) -> YouTubeUploadResult:
        try:
            data = completed.json() if completed.status_code in {200, 201} else {}
        except ValueError:
            raise UploadOutcomeUnknown("YouTube upload result could not be read") from None
        video_id = data.get("id") if isinstance(data, dict) else None
        if not isinstance(video_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", video_id):
            raise UploadOutcomeUnknown("YouTube upload session did not confirm a video id")
        return YouTubeUploadResult(video_id=video_id, url=f"https://www.youtube.com/watch?v={video_id}")

    def _resume_transfer(
        self, upload_url: str, authorization: dict[str, str], video_path: Path, size: int, status: HttpResponse,
        renew_session,
    ) -> HttpResponse:
        # A bounded continuation is safe only when the same session was
        # recorded before transfer and Google explicitly reports its offset.
        if status.headers.get("Retry-After"):
            raise UploadOutcomeUnknown("YouTube requested delayed upload recovery")
        acknowledged = status.headers.get("Range")
        if acknowledged is None:
            offset = 0
        else:
            prefix = re.fullmatch(r"bytes=0-([0-9]{1,20})", acknowledged)
            if prefix is None:
                raise UploadOutcomeUnknown("YouTube reported an invalid upload range")
            offset = int(prefix.group(1)) + 1
        if offset >= size:
            raise UploadOutcomeUnknown("YouTube did not report a resumable offset")
        renew_session(upload_url)
        try:
            with video_path.open("rb") as stream:
                stream.seek(offset)
                return self._http.put(
                    upload_url, headers={**authorization, "Content-Type": "video/mp4",
                                         "Content-Length": str(size - offset),
                                         "Content-Range": f"bytes {offset}-{size - 1}/{size}"},
                    data=stream, timeout=(10, 600), allow_redirects=False,
                )
        except RequestException:
            raise UploadOutcomeUnknown("YouTube resumed upload outcome is unknown") from None
