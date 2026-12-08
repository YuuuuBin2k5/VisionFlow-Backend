"""One trusted VisionFlow YouTube publish execution; designed for a worker/cron invocation."""
from __future__ import annotations

import argparse
import hashlib
import os
import tempfile
from pathlib import Path

import requests

from visionflow_publisher.youtube_resumable import UploadOutcomeUnknown, YouTubeResumableUploader, YouTubeUploadMetadata


class PublicationLeaseActive(RuntimeError):
    """Another worker still owns the attempt."""


def _required(name: str) -> str:
    value = (os.getenv(name) or "").strip()
    if not value:
        raise ValueError(f"{name} is required")
    return value


def _service_token(session: requests.Session, base_url: str) -> str:
    response = session.post(f"{base_url}/auth/token", data={"grant_type": "client_credentials", "client_id": _required("VISIONFLOW_PUBLISHER_CLIENT_ID"), "client_secret": _required("VISIONFLOW_PUBLISHER_CLIENT_SECRET"), "audience": _required("VISIONFLOW_AUTH_AUDIENCE"), "scope": "publish:execute"}, timeout=(5, 20))
    data = response.json() if response.status_code == 200 else {}
    token = data.get("access_token") if isinstance(data, dict) else None
    if not isinstance(token, str):
        raise RuntimeError("Control Plane did not issue publisher service token")
    return token


def _upload_manifest(session: requests.Session, manifest: dict[str, object], *, on_session=None) -> tuple[str, str]:
    with tempfile.TemporaryDirectory(prefix="visionflow-publish-") as directory:
        artifact_path = Path(directory) / "final.mp4"
        _download_verified_artifact(session, manifest, artifact_path)
        resume_url = manifest.get("resume_upload_session_url")
        if isinstance(resume_url, str) and on_session is not None:
            uploaded = YouTubeResumableUploader(session).resume(
                upload_url=resume_url, access_token=str(manifest["access_token"]),
                video_path=artifact_path, on_session=on_session,
            )
            return uploaded.video_id, uploaded.url

        # The control-plane manifest is canonical.  This adapter may trim and
        # upload it, but must not rewrite titles/descriptions or add #Shorts.
        raw_title = str(manifest.get("title", "VisionFlow Short")).strip()
        title = raw_title

        raw_desc = str(manifest.get("description") or "").strip()
        if not raw_desc:
            hashtags = [str(h) for h in manifest.get("hashtags", []) if isinstance(h, str) and str(h).strip()]
            if hashtags:
                description = f"{raw_title}\n\n{' '.join(hashtags)}"
            else:
                description = raw_title
        else:
            description = raw_desc

        # Forced unlisted mode per user preference (no scheduled publishAt)
        publish_at_iso = None
        privacy = "unlisted"

        uploaded = YouTubeResumableUploader(session).upload(
            access_token=str(manifest["access_token"]),
            video_path=artifact_path,
            on_session=on_session,
            metadata=YouTubeUploadMetadata(
                title=title[:100],
                description=description[:5000],
                tags=tuple(str(tag) for tag in manifest.get("tags", []) if isinstance(tag, str)),
                privacy_status="unlisted",
                publish_at_iso=None,
                self_declared_made_for_kids=False,
                category_id="28",
                default_language="vi",
                embeddable=True,
                license="youtube",
            ),
        )
    return uploaded.video_id, uploaded.url


def _download_verified_artifact(session: requests.Session, manifest: dict[str, object], destination_path: Path) -> None:
    """Download only the immutable export identified by the Control Plane manifest."""
    expected_size = manifest.get("artifact_byte_size")
    expected_checksum = manifest.get("artifact_checksum_sha256")
    if not isinstance(expected_size, int) or isinstance(expected_size, bool) or expected_size < 1:
        raise RuntimeError("Publish manifest has an invalid artifact size")
    if not isinstance(expected_checksum, str) or len(expected_checksum) != 64:
        raise RuntimeError("Publish manifest has an invalid artifact checksum")
    digest = hashlib.sha256()
    received_size = 0
    with session.get(str(manifest["artifact_download_url"]), stream=True, timeout=(10, 600)) as artifact_response:
        artifact_response.raise_for_status()
        with destination_path.open("wb") as destination:
            for chunk in artifact_response.iter_content(1024 * 1024):
                if chunk:
                    destination.write(chunk)
                    digest.update(chunk)
                    received_size += len(chunk)
    if received_size != expected_size:
        raise RuntimeError("Downloaded export size does not match the approved artifact")
    if digest.hexdigest() != expected_checksum.lower():
        raise RuntimeError("Downloaded export checksum does not match the approved artifact")


def execute(workflow_run_id: str, organization_id: str) -> str:
    base_url = _required("VISIONFLOW_CONTROL_PLANE_URL").rstrip("/")
    session = requests.Session()
    token = _service_token(session, base_url)
    headers = {"Authorization": f"Bearer {token}"}
    manifest_response = session.get(f"{base_url}/integrations/youtube/publish-manifests/{workflow_run_id}", params={"organization_id": organization_id}, headers=headers, timeout=(5, 30))
    manifest = manifest_response.json() if manifest_response.status_code == 200 else {}
    if not isinstance(manifest, dict):
        raise RuntimeError("Control Plane did not issue publish manifest")
    video_id, video_url = _upload_manifest(session, manifest)
    completed = session.post(f"{base_url}/integrations/youtube/publish-manifests/{workflow_run_id}/complete", headers=headers, json={"organization_id": organization_id, "publisher_connection_id": manifest["publisher_connection_id"], "video_id": video_id, "video_url": video_url}, timeout=(5, 30))
    completed.raise_for_status()
    return video_url


def _conflict_code(response) -> str | None:
    if response.status_code != 409 or not response.headers.get("content-type", "").startswith("application/json"):
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    detail = payload.get("detail") if isinstance(payload, dict) else None
    return detail.get("code") if isinstance(detail, dict) else None


def execute_publication_attempt(publication_attempt_id: str, organization_id: str) -> str | None:
    """Publish one durable retry; a finalized attempt is an idempotent no-op."""
    base_url = _required("VISIONFLOW_CONTROL_PLANE_URL").rstrip("/")
    session = requests.Session()
    token = _service_token(session, base_url)
    headers = {"Authorization": f"Bearer {token}"}
    claim = session.post(
        f"{base_url}/integrations/youtube/publication-attempts/{publication_attempt_id}/claim",
        headers=headers,
        json={"organization_id": organization_id, "supports_resume": True},
        timeout=(5, 30),
    )
    if claim.status_code == 409:
        code = _conflict_code(claim)
        if code in {"PUBLICATION_ATTEMPT_ALREADY_FINALIZED", "PUBLICATION_ATTEMPT_RECONCILING"}:
            return None
        raise PublicationLeaseActive("Publication attempt is currently leased")
    claim.raise_for_status()
    manifest = claim.json()
    if not isinstance(manifest, dict):
        raise RuntimeError("Control Plane did not issue publication attempt manifest")
    attempt_url = f"{base_url}/integrations/youtube/publication-attempts/{publication_attempt_id}"
    ownership = {
        "organization_id": organization_id,
        "publisher_connection_id": manifest["publisher_connection_id"],
        "lease_token": manifest["lease_token"],
    }

    def register_upload_session(url: str) -> None:
        try:
            saved = session.post(
                f"{attempt_url}/upload-session", headers=headers,
                json={**ownership, "session_url": url}, timeout=(5, 30),
            )
            saved.raise_for_status()
        except requests.RequestException:
            raise RuntimeError("Could not record YouTube upload session before transfer") from None

    if manifest.get("requires_upload_session_receipt") is True:
        try:
            video_id, video_url = _upload_manifest(session, manifest, on_session=register_upload_session)
        except UploadOutcomeUnknown as exc:
            raise PublicationLeaseActive("Awaiting reconciliation of saved upload") from exc
    else:
        mark_uploading = session.post(
            f"{attempt_url}/mark-uploading", headers=headers, json=ownership, timeout=(5, 30),
        )
        mark_uploading.raise_for_status()
        video_id, video_url = _upload_manifest(session, manifest)
    completed = session.post(
        f"{attempt_url}/complete",
        headers=headers,
        json={**ownership, "video_id": video_id, "video_url": video_url},
        timeout=(5, 30),
    )
    # A rejected completion may be an expired lease or a mismatched result.
    # Return a URL only after Control Plane accepted the result.
    if manifest.get("requires_upload_session_receipt") is True and _conflict_code(completed) == "YOUTUBE_PUBLICATION_UNVERIFIED":
        # Control Plane already committed the video ID for read-only reconciliation.
        return None
    completed.raise_for_status()
    return video_url


def record_failure(workflow_run_id: str, organization_id: str, publisher_connection_id: str, failure_code: str) -> None:
    base_url = _required("VISIONFLOW_CONTROL_PLANE_URL").rstrip("/")
    session = requests.Session()
    token = _service_token(session, base_url)
    response = session.post(f"{base_url}/integrations/youtube/publish-manifests/{workflow_run_id}/fail", headers={"Authorization": f"Bearer {token}"}, json={"organization_id": organization_id, "publisher_connection_id": publisher_connection_id, "failure_code": failure_code}, timeout=(5, 30))
    response.raise_for_status()


def record_publication_attempt_failure(publication_attempt_id: str, organization_id: str, failure_code: str) -> None:
    base_url = _required("VISIONFLOW_CONTROL_PLANE_URL").rstrip("/")
    session = requests.Session()
    token = _service_token(session, base_url)
    response = session.post(
        f"{base_url}/integrations/youtube/publication-attempts/{publication_attempt_id}/fail-terminal",
        headers={"Authorization": f"Bearer {token}"},
        json={"organization_id": organization_id, "failure_code": failure_code},
        timeout=(5, 30),
    )
    if response.status_code == 409 and response.headers.get("content-type", "").startswith("application/json"):
        detail = response.json().get("detail")
        if isinstance(detail, dict) and detail.get("code") == "PUBLICATION_ATTEMPT_ALREADY_FINALIZED":
            return
    response.raise_for_status()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Publish one approved VisionFlow video to YouTube")
    parser.add_argument("--workflow-run-id", required=True)
    parser.add_argument("--organization-id", required=True)
    arguments = parser.parse_args()
    print(execute(arguments.workflow_run_id, arguments.organization_id))
