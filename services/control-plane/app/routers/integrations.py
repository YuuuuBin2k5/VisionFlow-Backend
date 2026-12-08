from __future__ import annotations

import hmac
import logging
import re
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from os import getenv
from urllib.parse import urlencode

import requests
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import DateTime, String, cast, func, literal, or_, select
from sqlalchemy.orm import Session

from app.application.advance_workflow import AdvanceWorkflow, AdvanceWorkflowCommand, WorkflowStateConflict
from app.application.authorize_organization import AuthorizeOrganization
from app.application.begin_manual_publish import BeginManualPublish, BeginManualPublishCommand
from app.application.youtube_access_token import YouTubeAccessTokenRefresher
from app.application.youtube_publication_verification import (
    YOUTUBE_PROCESSING, YOUTUBE_PROCESSING_FAILED, YouTubePublicationUnverified, verify_youtube_publication,
)
from app.application.youtube_upload_session import (
    UPLOAD_SESSION_EXPIRED, UPLOAD_SESSION_STEP, YouTubeUploadSessionExpired,
    query_upload_video_id, validate_upload_session_url,
)
from app.core.config import ConfigurationError
from app.core.oidc import VerifiedIdentity
from app.core.publisher_oauth_state import issue_state, verify_state
from app.core.publisher_token_cipher import PublisherTokenCipher
from app.core.youtube_publisher import YouTubePublisherSettings
from app.core.tiktok_publisher import TikTokPublisherSettings
from app.services.tiktok_api_client import TikTokApiClient, TikTokApiException
from app.domain.authorization import Permission
from app.domain.workflow import WorkflowState
from app.infrastructure.database import get_session
from app.infrastructure.membership_repository import SqlAlchemyOrganizationMembershipRepository
from app.infrastructure.models import (
    MediaAsset,
    PublicationAttempt,
    PublishApproval,
    PublisherConnection,
    VideoProject,
    WorkflowRun,
    WorkflowStep,
)
from app.infrastructure.overlay_uploads import (
    OverlayUploadConfigurationError,
    OverlayUploadVerificationError,
    PrivateObjectPreviewIssuer,
)
from app.infrastructure.publisher_oauth_repository import PublisherOAuthAttemptRepository
from app.infrastructure.workflow_progression_repository import (
    SqlAlchemyWorkflowProgressionRepository,
    verify_approved_export_for_publish,
)
from app.routers.auth import require_identity

router = APIRouter(prefix="/integrations", tags=["integrations"])
_bg_logger = logging.getLogger(__name__)
_TIKTOK_PUBLISH_STEP_PREFIX = "publish:tiktok:"
_ACTIVE_TIKTOK_RECEIPT_STATES = ("initiating", "submitted", "reconciliation_required", "succeeded")
_VALID_MULTI_PUBLISH_PLATFORMS = frozenset({"tiktok", "youtube"})
_VALID_TIKTOK_POST_MODES = frozenset({"DIRECT_POST", "SHARE_TO_DRAFT"})
_VALID_TIKTOK_PRIVACY_LEVELS = frozenset({"PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "SELF_ONLY"})


def _validate_youtube_video_result(video_id: str, video_url: str) -> tuple[str, str]:
    clean_id = video_id.strip()
    clean_url = video_url.strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", clean_id) or clean_url != f"https://www.youtube.com/watch?v={clean_id}":
        raise ValueError("YouTube publish result is invalid")
    return clean_id, clean_url

class OAuthStartResponse(BaseModel): authorization_url: str
class PublisherConnectionResponse(BaseModel):
    id: uuid.UUID
    provider: str
    provider_account_id: str
    display_name: str
    status: str
    scopes: dict | None = None
class YouTubePublishManifest(BaseModel): workflow_run_id: uuid.UUID; publisher_connection_id: uuid.UUID; title: str; description: str; tags: list[str] = []; hashtags: list[str] = []; pinned_comment: str | None = None; metadata_sources: dict[str, str] = {}; artifact_download_url: str; artifact_expires_in_seconds: int; artifact_byte_size: int; artifact_checksum_sha256: str; access_token: str; access_token_expires_in_seconds: int; scheduled_at_iso: str | None = None; publish_at_iso: str | None = None
class CompleteYouTubePublishRequest(BaseModel): organization_id: uuid.UUID; publisher_connection_id: uuid.UUID; video_id: str; video_url: str
class FailYouTubePublishRequest(BaseModel): organization_id: uuid.UUID; publisher_connection_id: uuid.UUID; failure_code: str
class ClaimPublicationAttemptRequest(BaseModel):
    organization_id: uuid.UUID
    supports_resume: bool = False
class MarkPublicationAttemptUploadingRequest(BaseModel): organization_id: uuid.UUID; publisher_connection_id: uuid.UUID; lease_token: str
class YouTubePublicationAttemptManifest(YouTubePublishManifest):
    publication_attempt_id: uuid.UUID
    attempt_number: int
    lease_token: str
    requires_upload_session_receipt: bool = False
    resume_upload_session_url: str | None = Field(default=None, repr=False)
class SaveYouTubeUploadSessionRequest(MarkPublicationAttemptUploadingRequest): session_url: SecretStr
class CompletePublicationAttemptRequest(BaseModel): organization_id: uuid.UUID; publisher_connection_id: uuid.UUID; lease_token: str; video_id: str; video_url: str
class FailPublicationAttemptRequest(BaseModel): organization_id: uuid.UUID; publisher_connection_id: uuid.UUID; lease_token: str; failure_code: str
class FailPublicationAttemptTerminalRequest(BaseModel): organization_id: uuid.UUID; failure_code: str


class ConfirmExpiredPublicationRequest(BaseModel):
    organization_id: uuid.UUID
    video_id: str = Field(pattern=r"^[A-Za-z0-9_-]{11}$")
    evidence_note: str = Field(min_length=20, max_length=1000)

class MultiPublishTarget(BaseModel):
    publisher_connection_id: uuid.UUID
    platform: str = "tiktok"  # "tiktok" | "youtube"
    post_mode: str = "DIRECT_POST"  # "DIRECT_POST" | "SHARE_TO_DRAFT"
    privacy_level: str = "PUBLIC_TO_EVERYONE"  # "PUBLIC_TO_EVERYONE" | "MUTUAL_FOLLOW_FRIENDS" | "SELF_ONLY"
    title: str | None = None
    description: str | None = None
    hashtags: list[str] = []
    disable_comment: bool = False
    disable_duet: bool = False
    disable_stitch: bool = False
    is_aigc: bool = True

class MultiPublishRequest(BaseModel):
    organization_id: uuid.UUID
    workflow_run_id: uuid.UUID
    targets: list[MultiPublishTarget]
    note: str | None = None
    expected_revision: int | None = Field(default=None, ge=0)
    expected_artifact_sha256: str | None = Field(default=None, min_length=64, max_length=64)

class MultiPublishTargetResult(BaseModel):
    publisher_connection_id: uuid.UUID
    platform: str
    display_name: str
    status: str  # "success" | "publishing" | "failed"
    external_video_id: str | None = None
    external_url: str | None = None
    error_message: str | None = None

class MultiPublishResponse(BaseModel):
    workflow_run_id: uuid.UUID
    results: list[MultiPublishTargetResult]


@router.get("/publisher-connections", response_model=list[PublisherConnectionResponse])
def list_publisher_connections(organization_id: uuid.UUID, identity: VerifiedIdentity = Depends(require_identity), session: Session = Depends(get_session)) -> list[PublisherConnectionResponse]:
    try:
        AuthorizeOrganization(SqlAlchemyOrganizationMembershipRepository(session)).require(identity.subject, organization_id, Permission.WORKFLOW_VIEW, identity.email)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Organization permission denied") from exc
    rows = session.scalars(select(PublisherConnection).where(PublisherConnection.organization_id == organization_id).order_by(PublisherConnection.created_at.desc())).all()
    return [
        PublisherConnectionResponse(
            id=row.id,
            provider=row.provider,
            provider_account_id=row.provider_account_id,
            display_name=row.display_name,
            status=row.status,
            scopes=row.scopes if isinstance(row.scopes, dict) else None,
        )
        for row in rows
    ]

@router.post("/youtube/oauth/start", response_model=OAuthStartResponse)
def start_youtube_oauth(organization_id: uuid.UUID, identity: VerifiedIdentity = Depends(require_identity), session: Session = Depends(get_session)) -> OAuthStartResponse:
    try:
        AuthorizeOrganization(SqlAlchemyOrganizationMembershipRepository(session)).require(identity.subject, organization_id, Permission.PUBLISH_EXECUTE, identity.email)
        settings = YouTubePublisherSettings.from_env()
        state, digest, expires = issue_state(organization_id, identity.subject, provider="youtube")
        PublisherOAuthAttemptRepository(session).create(organization_id=organization_id, provider="youtube", state_digest=digest, requested_by_subject=identity.subject, expires_at=datetime.fromtimestamp(expires, UTC))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Organization permission denied") from exc
    except (ConfigurationError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="YouTube integration is unavailable") from exc
    query = urlencode({"client_id":settings.client_id,"redirect_uri":settings.redirect_uri,"response_type":"code","scope":"https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly","access_type":"offline","prompt":"consent","state":state})
    return OAuthStartResponse(authorization_url=f"https://accounts.google.com/o/oauth2/v2/auth?{query}")


@router.post("/tiktok/oauth/start", response_model=OAuthStartResponse)
def start_tiktok_oauth(organization_id: uuid.UUID, identity: VerifiedIdentity = Depends(require_identity), session: Session = Depends(get_session)) -> OAuthStartResponse:
    try:
        AuthorizeOrganization(SqlAlchemyOrganizationMembershipRepository(session)).require(identity.subject, organization_id, Permission.PUBLISH_EXECUTE, identity.email)
        settings = TikTokPublisherSettings.from_env()
        state, digest, expires = issue_state(organization_id, identity.subject, provider="tiktok")
        PublisherOAuthAttemptRepository(session).create(organization_id=organization_id, provider="tiktok", state_digest=digest, requested_by_subject=identity.subject, expires_at=datetime.fromtimestamp(expires, UTC))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Organization permission denied") from exc
    except (ConfigurationError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="TikTok integration is unavailable") from exc
    query = urlencode({"client_key": settings.client_key, "scope": "user.info.basic,video.publish,video.upload", "response_type": "code", "redirect_uri": settings.redirect_uri, "state": state})
    return OAuthStartResponse(authorization_url=f"https://www.tiktok.com/v2/auth/authorize/?{query}")


@router.get("/tiktok/oauth/callback")
def complete_tiktok_oauth(code: str, state: str, session: Session = Depends(get_session)) -> RedirectResponse:
    try:
        payload = verify_state(state, provider="tiktok")
        organization_id = uuid.UUID(str(payload["o"]))
        subject = str(payload["s"])
        nonce_digest = __import__("hashlib").sha256(str(payload["n"]).encode()).hexdigest()
        PublisherOAuthAttemptRepository(session).consume(organization_id=organization_id, provider="tiktok", state_digest=nonce_digest, requested_by_subject=subject)
        settings = TikTokPublisherSettings.from_env()
        redirect_url = _console_callback_url("tiktok_oauth=connected")
        client = TikTokApiClient()
        tokens = client.exchange_authorization_code(code=code, client_key=settings.client_key, client_secret=settings.client_secret, redirect_uri=settings.redirect_uri)
        refresh_token = tokens.get("refresh_token")
        access_token = tokens.get("access_token")
        open_id = tokens.get("open_id") or "unknown_tiktok_user"
        if not isinstance(refresh_token, str) or not isinstance(access_token, str):
            raise ValueError("TikTok did not return valid OAuth tokens.")

        try:
            user_info = client.get_user_info(access_token)
        except Exception:
            user_info = {}

        display_name = user_info.get("display_name") or user_info.get("username") or f"TikTok Creator (@{open_id[:8]})"
        scopes = {"granted": tokens.get("scope", "user.info.basic,video.publish,video.upload"), "avatar_url": user_info.get("avatar_url", ""), "username": user_info.get("username", "")}

        connection = session.scalar(select(PublisherConnection).where(PublisherConnection.organization_id == organization_id, PublisherConnection.provider == "tiktok", PublisherConnection.provider_account_id == open_id))
        encrypted = PublisherTokenCipher.from_env().encrypt(refresh_token)
        if connection is None:
            session.add(PublisherConnection(organization_id=organization_id, provider="tiktok", provider_account_id=open_id, display_name=display_name, encrypted_refresh_token=encrypted, scopes=scopes, status="active", connected_by_subject=subject))
        else:
            connection.display_name, connection.encrypted_refresh_token, connection.scopes, connection.status, connection.connected_by_subject = display_name, encrypted, scopes, "active", subject
        session.commit()
    except ConfigurationError as exc:
        session.rollback()
        _bg_logger.warning("TikTok OAuth configuration unavailable (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="TikTok integration is unavailable") from None
    except Exception as exc:
        session.rollback()
        _bg_logger.warning("TikTok OAuth callback failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=400, detail="TikTok connection could not be completed") from None
    return RedirectResponse(redirect_url, status_code=status.HTTP_303_SEE_OTHER)


@router.get("/youtube/oauth/callback")
def complete_youtube_oauth(code: str, state: str, session: Session = Depends(get_session)) -> RedirectResponse:
    try:
        payload = verify_state(state, provider="youtube")
        organization_id = uuid.UUID(str(payload["o"]))
        subject = str(payload["s"])
        nonce_digest = __import__("hashlib").sha256(str(payload["n"]).encode()).hexdigest()
        PublisherOAuthAttemptRepository(session).consume(organization_id=organization_id, provider="youtube", state_digest=nonce_digest, requested_by_subject=subject)
        settings = YouTubePublisherSettings.from_env()
        redirect_url = _console_callback_url("youtube_oauth=connected")
        token = requests.post("https://oauth2.googleapis.com/token", data={"code": code, "client_id": settings.client_id, "client_secret": settings.client_secret, "redirect_uri": settings.redirect_uri, "grant_type": "authorization_code"}, timeout=(3, 20))
        if token.status_code != 200:
            raise ValueError("Google authorization code exchange failed")
        tokens = token.json()
        refresh_token = tokens.get("refresh_token")
        access_token = tokens.get("access_token")
        if not isinstance(refresh_token, str) or not isinstance(access_token, str):
            raise ValueError("Google did not return reusable OAuth credentials")
        channel = requests.get("https://www.googleapis.com/youtube/v3/channels", params={"part":"id,snippet","mine":"true"}, headers={"Authorization": f"Bearer {access_token}"}, timeout=(3, 20))
        data = channel.json() if channel.status_code == 200 else {}
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
            raise ValueError("Google account has no uniquely selectable YouTube channel")
        item = items[0]; channel_id = item.get("id"); snippet = item.get("snippet")
        title = snippet.get("title") if isinstance(snippet, dict) else None
        if not isinstance(channel_id, str) or not isinstance(title, str): raise ValueError("YouTube channel identity is invalid")
        connection = session.scalar(select(PublisherConnection).where(PublisherConnection.organization_id == organization_id, PublisherConnection.provider == "youtube", PublisherConnection.provider_account_id == channel_id))
        encrypted = PublisherTokenCipher.from_env().encrypt(refresh_token)
        if connection is None:
            session.add(PublisherConnection(organization_id=organization_id, provider="youtube", provider_account_id=channel_id, display_name=title, encrypted_refresh_token=encrypted, scopes={"granted": tokens.get("scope", "https://www.googleapis.com/auth/youtube.upload")}, status="active", connected_by_subject=subject))
        else:
            connection.display_name, connection.encrypted_refresh_token, connection.status, connection.connected_by_subject = title, encrypted, "active", subject
        session.commit()
    except ConfigurationError as exc:
        session.rollback()
        _bg_logger.warning("YouTube OAuth configuration unavailable (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="YouTube integration is unavailable") from None
    except (ValueError, requests.RequestException) as exc:
        session.rollback()
        _bg_logger.warning("YouTube OAuth callback failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=400, detail="YouTube connection could not be completed") from None
    return RedirectResponse(redirect_url, status_code=status.HTTP_303_SEE_OTHER)


def _console_callback_url(param: str = "youtube_oauth=connected") -> str:
    """Return a configured HTTPS console origin only; never trust a browser redirect parameter."""
    from urllib.parse import urlsplit

    origins = [value.strip().rstrip("/") for value in (getenv("VISIONFLOW_WEB_ORIGINS") or "").split(",") if value.strip()]
    if not origins:
        raise ConfigurationError("VISIONFLOW_WEB_ORIGINS must configure an HTTPS console origin")
    parsed = urlsplit(origins[0])
    if parsed.scheme != "https" or not parsed.netloc or parsed.query or parsed.fragment:
        raise ConfigurationError("VISIONFLOW_WEB_ORIGINS must configure an HTTPS console origin")
    return f"{origins[0]}/?{param}"


@router.post("/multi-publish", response_model=MultiPublishResponse)
def dispatch_multi_publish(
    request: MultiPublishRequest,
    identity: VerifiedIdentity = Depends(require_identity),
    session: Session = Depends(get_session)
) -> MultiPublishResponse:
    """
    Điều phối xuất bản đa nền tảng (TikTok + YouTube) cho một video đã duyệt.
    Bắt buộc workflow ở trạng thái APPROVED và khớp revision/checksum MP4 đã duyệt.
    """
    try:
        AuthorizeOrganization(SqlAlchemyOrganizationMembershipRepository(session)).require(
            identity.subject, request.organization_id, Permission.PUBLISH_EXECUTE, identity.email
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Organization permission denied") from exc

    if not request.targets:
        raise HTTPException(status_code=422, detail="At least one publish target is required")

    seen_connection_ids: set[uuid.UUID] = set()
    for target in request.targets:
        if target.publisher_connection_id in seen_connection_ids:
            raise HTTPException(status_code=422, detail="Duplicate publisher_connection_id in publish targets")
        seen_connection_ids.add(target.publisher_connection_id)
        normalized_platform = target.platform.lower()
        if normalized_platform not in _VALID_MULTI_PUBLISH_PLATFORMS:
            raise HTTPException(status_code=422, detail=f"Unsupported publish platform: {target.platform}")
        if normalized_platform == "tiktok":
            if target.post_mode not in _VALID_TIKTOK_POST_MODES:
                raise HTTPException(status_code=422, detail=f"Unsupported TikTok post_mode: {target.post_mode}")
            if target.privacy_level not in _VALID_TIKTOK_PRIVACY_LEVELS:
                raise HTTPException(status_code=422, detail=f"Unsupported TikTok privacy_level: {target.privacy_level}")

    youtube_targets = [t for t in request.targets if t.platform.lower() == "youtube"]
    if len(youtube_targets) > 1:
        raise HTTPException(status_code=422, detail="Only one YouTube target can be dispatched per workflow run")

    workflow = session.scalar(
        select(WorkflowRun)
        .join(VideoProject)
        .where(VideoProject.organization_id == request.organization_id, WorkflowRun.id == request.workflow_run_id)
        .with_for_update()
    )
    if not workflow:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    if (workflow.input_payload or {}).get("production_intake") is True:
        raise HTTPException(409, "Use the Production publication command for this workflow.")
    if workflow.state != WorkflowState.APPROVED.value:
        raise HTTPException(status_code=409, detail=f"Workflow state {workflow.state} is not publishable")

    try:
        approved_asset = verify_approved_export_for_publish(
            session,
            workflow,
            request.organization_id,
            expected_revision=request.expected_revision,
            expected_artifact_sha256=request.expected_artifact_sha256,
            lock_approval=True,
        )
    except WorkflowStateConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    project = session.get(VideoProject, workflow.project_id)
    video_title = project.title if project else "Video"

    download_url: str | None = None
    try:
        preview = PrivateObjectPreviewIssuer.from_env().issue_final_export(
            workflow_run_id=workflow.id,
            object_key=approved_asset.object_key,
        )
        download_url = preview.download_url
    except Exception:
        download_url = approved_asset.object_key if str(approved_asset.object_key).startswith("http") else None

    results: list[MultiPublishTargetResult] = []
    tiktok_targets = [t for t in request.targets if t.platform.lower() != "youtube"]

    for target in tiktok_targets:
        step_key = f"{_TIKTOK_PUBLISH_STEP_PREFIX}{target.publisher_connection_id}"
        existing_receipt = session.scalar(
            select(WorkflowStep)
            .where(WorkflowStep.workflow_run_id == workflow.id, WorkflowStep.step_key == step_key)
            .with_for_update()
        )
        if existing_receipt is not None and existing_receipt.state in _ACTIVE_TIKTOK_RECEIPT_STATES:
            raise HTTPException(
                status_code=409,
                detail="TikTok publish was already initiated for this workflow and channel; reconcile before retrying",
            )

    for target in tiktok_targets:
        connection = session.scalar(
            select(PublisherConnection).where(
                PublisherConnection.id == target.publisher_connection_id,
                PublisherConnection.organization_id == request.organization_id,
                PublisherConnection.status == "active",
            )
        )
        if not connection or connection.provider.lower() != target.platform.lower():
            results.append(
                MultiPublishTargetResult(
                    publisher_connection_id=target.publisher_connection_id,
                    platform=target.platform,
                    display_name=f"Channel {str(target.publisher_connection_id)[:8]}",
                    status="failed",
                    error_message="Kênh chưa được kết nối hoặc đã bị vô hiệu hóa.",
                )
            )
            continue

        target_title = target.title or video_title
        if target.hashtags:
            hashtag_str = " ".join([h if h.startswith("#") else f"#{h}" for h in target.hashtags])
            target_caption = f"{target_title} {hashtag_str}".strip()
        else:
            target_caption = target_title

        if connection.provider.lower() == "tiktok":
            try:
                if not download_url:
                    raise ValueError("Không tìm thấy URL video hợp lệ để gửi cho TikTok.")
                cipher = PublisherTokenCipher.from_env()
                refresh_tok = cipher.decrypt(connection.encrypted_refresh_token)
                settings = TikTokPublisherSettings.from_env()
                client = TikTokApiClient()

                tokens = client.refresh_access_token(
                    refresh_token=refresh_tok,
                    client_key=settings.client_key,
                    client_secret=settings.client_secret,
                )
                act = tokens.get("access_token") if isinstance(tokens, dict) else None
                if not isinstance(act, str) or not act.strip():
                    raise ValueError("TikTok không trả về access token hợp lệ.")
            except ValueError as exc:
                results.append(
                    MultiPublishTargetResult(
                        publisher_connection_id=connection.id,
                        platform="tiktok",
                        display_name=connection.display_name,
                        status="failed",
                        error_message=str(exc),
                    )
                )
                continue
            except Exception:
                results.append(
                    MultiPublishTargetResult(
                        publisher_connection_id=connection.id,
                        platform="tiktok",
                        display_name=connection.display_name,
                        status="failed",
                        error_message="Không thể xác thực kết nối TikTok lúc này. Kiểm tra lại kết nối kênh.",
                    )
                )
                continue

            step_key = f"{_TIKTOK_PUBLISH_STEP_PREFIX}{connection.id}"
            step = session.scalar(
                select(WorkflowStep)
                .where(WorkflowStep.workflow_run_id == workflow.id, WorkflowStep.step_key == step_key)
                .with_for_update()
            )
            if step is not None and step.state in _ACTIVE_TIKTOK_RECEIPT_STATES:
                raise HTTPException(
                    status_code=409,
                    detail="TikTok publish was already initiated for this workflow and channel; reconcile before retrying",
                )
            receipt_payload = {
                "provider": "tiktok",
                "publisher_connection_id": str(connection.id),
                "post_mode": target.post_mode,
                "privacy_level": target.privacy_level,
                "artifact_asset_id": str(approved_asset.id),
                "artifact_checksum_sha256": approved_asset.checksum_sha256,
                "initiated_by": identity.subject,
                "initiated_at": datetime.now(UTC).isoformat(),
            }
            if step is None:
                step = WorkflowStep(
                    workflow_run_id=workflow.id,
                    step_key=step_key,
                    state="initiating",
                    attempt_count=1,
                    output_payload=receipt_payload,
                )
                session.add(step)
            else:
                step.state = "initiating"
                step.attempt_count = (step.attempt_count or 0) + 1
                step.output_payload = receipt_payload
            session.commit()

            try:
                res = client.init_video_publish(
                    access_token=act,
                    video_url=download_url,
                    title=target_caption,
                    post_mode=target.post_mode,
                    privacy_level=target.privacy_level,
                    disable_comment=target.disable_comment,
                    disable_duet=target.disable_duet,
                    disable_stitch=target.disable_stitch,
                    is_aigc=target.is_aigc,
                )
                publish_id = res.get("publish_id") if isinstance(res, dict) else None
                locked_step = session.scalar(
                    select(WorkflowStep)
                    .where(WorkflowStep.workflow_run_id == workflow.id, WorkflowStep.step_key == step_key)
                    .with_for_update()
                )
                if isinstance(publish_id, str) and publish_id.strip():
                    clean_publish_id = publish_id.strip()
                    if locked_step is not None:
                        locked_step.state = "submitted"
                        locked_step.output_payload = {
                            **(locked_step.output_payload or {}),
                            "publish_id": clean_publish_id,
                            "submitted_at": datetime.now(UTC).isoformat(),
                        }
                        session.commit()
                    results.append(
                        MultiPublishTargetResult(
                            publisher_connection_id=connection.id,
                            platform="tiktok",
                            display_name=connection.display_name,
                            status="publishing",
                            external_video_id=clean_publish_id,
                            external_url=None,
                        )
                    )
                else:
                    if locked_step is not None:
                        locked_step.state = "reconciliation_required"
                        locked_step.output_payload = {
                            **(locked_step.output_payload or {}),
                            "error_code": "MISSING_PUBLISH_ID",
                        }
                        session.commit()
                    results.append(
                        MultiPublishTargetResult(
                            publisher_connection_id=connection.id,
                            platform="tiktok",
                            display_name=connection.display_name,
                            status="failed",
                            error_message="TikTok không trả về publish_id; cần kiểm tra trên TikTok trước khi thử lại.",
                        )
                    )
            except TikTokApiException as exc:
                locked_step = session.scalar(
                    select(WorkflowStep)
                    .where(WorkflowStep.workflow_run_id == workflow.id, WorkflowStep.step_key == step_key)
                    .with_for_update()
                )
                deterministic_client_reject = exc.status_code is not None and 400 <= exc.status_code < 500
                if locked_step is not None:
                    locked_step.state = "failed" if deterministic_client_reject else "reconciliation_required"
                    locked_step.output_payload = {
                        **(locked_step.output_payload or {}),
                        "error_code": exc.error_code or (f"HTTP_{exc.status_code}" if exc.status_code else "AMBIGUOUS_PROVIDER_OUTCOME"),
                    }
                    session.commit()
                results.append(
                    MultiPublishTargetResult(
                        publisher_connection_id=connection.id,
                        platform="tiktok",
                        display_name=connection.display_name,
                        status="failed",
                        error_message=(
                            "TikTok từ chối yêu cầu khởi tạo xuất bản. Kiểm tra quyền kênh và cấu hình video."
                            if deterministic_client_reject
                            else "Không rõ TikTok đã nhận video hay chưa; cần kiểm tra trên TikTok trước khi thử lại."
                        ),
                    )
                )
            except Exception:
                locked_step = session.scalar(
                    select(WorkflowStep)
                    .where(WorkflowStep.workflow_run_id == workflow.id, WorkflowStep.step_key == step_key)
                    .with_for_update()
                )
                if locked_step is not None:
                    locked_step.state = "reconciliation_required"
                    locked_step.output_payload = {
                        **(locked_step.output_payload or {}),
                        "error_code": "UNEXPECTED_DISPATCH_ERROR",
                    }
                    session.commit()
                results.append(
                    MultiPublishTargetResult(
                        publisher_connection_id=connection.id,
                        platform="tiktok",
                        display_name=connection.display_name,
                        status="failed",
                        error_message="Không rõ TikTok đã nhận video hay chưa; cần kiểm tra trên TikTok trước khi thử lại.",
                    )
                )

    if youtube_targets:
        workflow = session.scalar(
            select(WorkflowRun)
            .join(VideoProject)
            .where(VideoProject.organization_id == request.organization_id, WorkflowRun.id == request.workflow_run_id)
            .with_for_update()
        )
        if workflow is None:
            raise HTTPException(status_code=404, detail="Workflow run not found")

    for target in youtube_targets:
        connection = session.scalar(
            select(PublisherConnection).where(
                PublisherConnection.id == target.publisher_connection_id,
                PublisherConnection.organization_id == request.organization_id,
                PublisherConnection.provider == "youtube",
                PublisherConnection.status == "active",
            )
        )
        if not connection:
            results.append(
                MultiPublishTargetResult(
                    publisher_connection_id=target.publisher_connection_id,
                    platform="youtube",
                    display_name=f"Channel {str(target.publisher_connection_id)[:8]}",
                    status="failed",
                    error_message="Kênh YouTube chưa được kết nối hoặc đã bị vô hiệu hóa.",
                )
            )
            continue

        try:
            existing_manifest = dict(workflow.prompt_manifest) if isinstance(workflow.prompt_manifest, dict) else {}
            existing_user = existing_manifest.get("publish_metadata_user")
            merged_user = dict(existing_user) if isinstance(existing_user, dict) else {}
            prior_yt = merged_user.get("youtube") if isinstance(merged_user.get("youtube"), dict) else {}
            yt_override = dict(prior_yt)
            if target.title:
                yt_override["title"] = target.title
            if target.description is not None:
                yt_override["description"] = target.description
            if target.hashtags:
                yt_override["hashtags"] = list(target.hashtags)
            merged_user["youtube"] = yt_override
            existing_manifest["publish_metadata_user"] = merged_user
            workflow.prompt_manifest = existing_manifest
            session.flush()

            BeginManualPublish(AdvanceWorkflow(SqlAlchemyWorkflowProgressionRepository(session))).execute(
                BeginManualPublishCommand(
                    organization_id=request.organization_id,
                    workflow_run_id=workflow.id,
                    publisher_connection_id=connection.id,
                    publisher_provider=connection.provider,
                    publisher_account_id=connection.provider_account_id,
                    requested_by_subject=identity.subject,
                    note=request.note,
                )
            )

            results.append(
                MultiPublishTargetResult(
                    publisher_connection_id=connection.id,
                    platform="youtube",
                    display_name=connection.display_name,
                    status="publishing",
                    external_video_id=None,
                    external_url=None,
                )
            )
        except WorkflowStateConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception:
            results.append(
                MultiPublishTargetResult(
                    publisher_connection_id=connection.id,
                    platform="youtube",
                    display_name=connection.display_name,
                    status="failed",
                    error_message="Không thể tạo yêu cầu xuất bản YouTube lúc này.",
                )
            )

    return MultiPublishResponse(workflow_run_id=request.workflow_run_id, results=results)



@router.get("/youtube/publish-manifests/{workflow_run_id}", response_model=YouTubePublishManifest)
def get_youtube_publish_manifest(workflow_run_id: uuid.UUID, organization_id: uuid.UUID, identity: VerifiedIdentity = Depends(require_identity), session: Session = Depends(get_session)) -> YouTubePublishManifest:
    """Issue one short-lived, service-only manifest for an approved publish handoff."""
    try:
        _require_publisher_identity(identity)
        workflow = session.scalar(select(WorkflowRun).join(VideoProject).where(VideoProject.organization_id == organization_id, WorkflowRun.id == workflow_run_id))
        if workflow is None or workflow.state != WorkflowState.PUBLISHING.value:
            raise LookupError()
        publish = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_run_id == workflow_run_id, WorkflowStep.step_key == "publish"))
        payload = publish.output_payload if publish and isinstance(publish.output_payload, dict) else {}
        connection_id = payload.get("publisher_connection_id")
        if not isinstance(connection_id, str):
            raise LookupError()
        if (workflow.input_payload or {}).get("production_intake") is True:
            raise HTTPException(409, "Production requires a leased publication attempt.")
        return _issue_youtube_manifest(session, workflow, organization_id, uuid.UUID(connection_id))
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Publisher service identity is not authorized") from exc
    except (LookupError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Publish handoff not found") from exc
    except (ConfigurationError, OverlayUploadConfigurationError) as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Publisher service is unavailable") from exc
    except OverlayUploadVerificationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Publish artifact is invalid") from exc


@router.post("/youtube/publication-attempts/{publication_attempt_id}/claim", response_model=YouTubePublicationAttemptManifest)
def claim_youtube_publication_attempt(publication_attempt_id: uuid.UUID, request: ClaimPublicationAttemptRequest, identity: VerifiedIdentity = Depends(require_identity), session: Session = Depends(get_session)) -> YouTubePublicationAttemptManifest:
    """Claim a durable retry before issuing its short-lived YouTube credentials."""
    try:
        _require_publisher_identity(identity)
        attempt = _publication_attempt_for_update(session, publication_attempt_id, request.organization_id)
        if attempt is None:
            raise LookupError()
        now = datetime.now(UTC)
        if attempt.state == "succeeded":
            raise _AttemptAlreadyFinalized()
        if attempt.state == "failed":
            raise _AttemptAlreadyFinalized()
        if attempt.state == "claimed" and attempt.lease_expires_at is not None and attempt.lease_expires_at > now:
            raise _AttemptLeaseActive()
        workflow = session.get(WorkflowRun, attempt.workflow_run_id)
        production = workflow is not None and (workflow.input_payload or {}).get("production_intake") is True
        resume_url = None
        if attempt.state == "uploading":
            if production and (attempt.external_video_id or attempt.failure_code in {UPLOAD_SESSION_EXPIRED, YOUTUBE_PROCESSING_FAILED}):
                raise _AttemptReconciling()
            if production:
                receipt = session.scalar(select(WorkflowStep).where(
                    WorkflowStep.workflow_run_id == workflow.id,
                    WorkflowStep.step_key == f"{UPLOAD_SESSION_STEP}:{attempt.id}",
                    WorkflowStep.state == "recorded",
                ))
                if receipt is not None:
                    if not request.supports_resume or attempt.external_video_id or workflow.state != WorkflowState.PUBLISHING:
                        raise _AttemptReconciling()
                    if attempt.lease_expires_at and attempt.lease_expires_at > now:
                        raise _AttemptLeaseActive()
                    artifact = SqlAlchemyWorkflowProgressionRepository(session)._approved_artifact_payload(workflow)
                    resume_url = _saved_youtube_upload_url(receipt, artifact)
            if resume_url is None and (not production or (attempt.lease_expires_at and attempt.lease_expires_at > now)):
                raise _AttemptLeaseActive()
            # A previous publisher build could mark a Production attempt before
            # saving its upload session. Both builds require the receipt before bytes.
        elif attempt.state not in {"pending", "requested", "claimed"}:
            raise _AttemptAlreadyFinalized()
        if workflow is None or workflow.state not in {WorkflowState.PUBLISHING.value, WorkflowState.FAILED.value}:
            raise LookupError()
        from app.application.delegated_publication import require_delegation_for_transfer

        if not require_delegation_for_transfer(
            session, workflow, attempt, request.organization_id, transfer_started=resume_url is not None,
        ):
            if resume_url is not None:
                raise _AttemptReconciling()
            raise _AttemptAlreadyFinalized()
        attempt.state = "uploading" if resume_url else "claimed"
        attempt.lease_token = secrets.token_hex(32)
        attempt.lease_expires_at = now + timedelta(minutes=2)
        manifest = _issue_youtube_manifest(session, workflow, request.organization_id, attempt.publisher_connection_id)
        session.commit()
        return YouTubePublicationAttemptManifest(
            **manifest.model_dump(), publication_attempt_id=attempt.id, attempt_number=attempt.attempt_number,
            lease_token=attempt.lease_token,
            requires_upload_session_receipt=production,
            resume_upload_session_url=resume_url,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Publisher service identity is not authorized") from exc
    except _AttemptLeaseActive as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"code": "PUBLICATION_ATTEMPT_LEASE_ACTIVE"}) from exc
    except _AttemptReconciling as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"code": "PUBLICATION_ATTEMPT_RECONCILING"}) from exc
    except _AttemptAlreadyFinalized as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"code": "PUBLICATION_ATTEMPT_ALREADY_FINALIZED"}) from exc
    except WorkflowStateConflict as exc:
        raise HTTPException(422, "Delegated export verification failed") from exc
    except (LookupError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Publication attempt not found") from exc
    except (ConfigurationError, OverlayUploadConfigurationError) as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Publisher service is unavailable") from exc
    except OverlayUploadVerificationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Publish artifact is invalid") from exc


@router.post("/youtube/publication-attempts/{publication_attempt_id}/mark-uploading")
def mark_youtube_publication_attempt_uploading(publication_attempt_id: uuid.UUID, request: MarkPublicationAttemptUploadingRequest, identity: VerifiedIdentity = Depends(require_identity), session: Session = Depends(get_session)) -> dict[str, str]:
    """Create a durable external-side-effect boundary before contacting YouTube."""
    try:
        _require_publisher_identity(identity)
        attempt = _publication_attempt_for_update(session, publication_attempt_id, request.organization_id)
        if attempt is None or attempt.publisher_connection_id != request.publisher_connection_id:
            raise LookupError()
        _require_attempt_lease(attempt, request.lease_token)
        attempt.state = "uploading"
        session.commit()
        return {"publication_attempt_id": str(attempt.id), "state": attempt.state}
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Publisher service identity is not authorized") from exc
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Publication attempt not found") from exc
    except _AttemptLeaseInvalid as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"code": "PUBLICATION_ATTEMPT_LEASE_INVALID"}) from exc


@router.post("/youtube/publication-attempts/{publication_attempt_id}/upload-session", status_code=204)
def save_youtube_upload_session(
    publication_attempt_id: uuid.UUID, request: SaveYouTubeUploadSessionRequest,
    identity: VerifiedIdentity = Depends(require_identity), session: Session = Depends(get_session),
):
    try:
        _require_publisher_identity(identity)
        url = request.session_url.get_secret_value()
        validate_upload_session_url(url)
        attempt = _publication_attempt_for_update(session, publication_attempt_id, request.organization_id)
        if not attempt or attempt.publisher_connection_id != request.publisher_connection_id:
            raise LookupError()
        workflow = session.get(WorkflowRun, attempt.workflow_run_id)
        if not workflow or workflow.state != WorkflowState.PUBLISHING or workflow.input_payload.get("production_intake") is not True:
            raise LookupError()
        _require_attempt_lease(attempt, request.lease_token)
        artifact = SqlAlchemyWorkflowProgressionRepository(session)._approved_artifact_payload(workflow)
        cipher = PublisherTokenCipher.for_upload_sessions()
        key = f"{UPLOAD_SESSION_STEP}:{attempt.id}"
        step = session.scalar(select(WorkflowStep).where(
            WorkflowStep.workflow_run_id == workflow.id, WorkflowStep.step_key == key,
        ))
        from app.application.delegated_publication import require_delegation_for_transfer

        if not require_delegation_for_transfer(
            session, workflow, attempt, request.organization_id, transfer_started=step is not None,
        ):
            raise HTTPException(409, "Publication delegation was revoked")
        if step is not None:
            if cipher.decrypt(step.output_payload["encrypted_url"]) != url:
                raise HTTPException(409, "An upload session is already registered for this attempt")
        else:
            session.add(WorkflowStep(workflow_run_id=workflow.id, step_key=key, state="recorded", output_payload={
                "encrypted_url": cipher.encrypt(url), "artifact_id": artifact["asset_id"],
                "checksum": artifact["checksum_sha256"], "byte_size": artifact["byte_size"],
            }))
        attempt.state = "uploading"
        attempt.lease_expires_at = datetime.now(UTC) + timedelta(minutes=15)
        session.commit()
    except PermissionError:
        raise HTTPException(403, "Publisher service identity is not authorized") from None
    except LookupError:
        raise HTTPException(404, "Publication attempt not found") from None
    except (_AttemptLeaseInvalid, WorkflowStateConflict):
        raise HTTPException(409, "Publication session cannot be recorded") from None
    except ConfigurationError:
        raise HTTPException(503, "Upload session encryption is unavailable") from None
    except ValueError:
        raise HTTPException(422, "Invalid upload session") from None


def _production_connection_token(session, attempt, organization_id):
    connection = session.scalar(select(PublisherConnection).where(
        PublisherConnection.id == attempt.publisher_connection_id,
        PublisherConnection.organization_id == organization_id,
        PublisherConnection.provider == "youtube", PublisherConnection.status == "active",
    ))
    if connection is None:
        raise LookupError()
    token = YouTubeAccessTokenRefresher(
        requests, PublisherTokenCipher.from_env(), YouTubePublisherSettings.from_env(),
    ).refresh(connection.encrypted_refresh_token)
    return connection.provider_account_id, token.value


def _verify_production_video(session, attempt, organization_id, video_id, *, credentials=None):
    channel_id, token = credentials or _production_connection_token(session, attempt, organization_id)
    evidence = verify_youtube_publication(
        requests, access_token=token, video_id=video_id, channel_id=channel_id, privacy_status="unlisted",
    )
    return {
        "verified_channel_id": evidence.channel_id, "verified_processing_status": evidence.processing_status,
        "verified_privacy_status": evidence.privacy_status,
    }


def _finish_publication_attempt(session, attempt, workflow, organization_id, video_id, video_url, verified):
    if workflow is not None and (workflow.input_payload or {}).get("production_intake") is True:
        session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"youtube:{video_id}", 0))))
        existing = session.scalar(select(PublicationAttempt.id).join(PublisherConnection).where(
            PublisherConnection.provider == "youtube",
            PublicationAttempt.state == "succeeded",
            PublicationAttempt.external_video_id == video_id, PublicationAttempt.id != attempt.id,
        ).limit(1))
        if existing:
            raise HTTPException(409, "YouTube video is already associated with another attempt.")
    attempt.state = "succeeded"
    attempt.external_video_id = video_id
    attempt.external_url = video_url
    attempt.failure_code = None
    attempt.lease_token = None
    attempt.lease_expires_at = None
    if workflow is not None and workflow.state == WorkflowState.PUBLISHING.value:
        AdvanceWorkflow(SqlAlchemyWorkflowProgressionRepository(session)).execute(
            AdvanceWorkflowCommand(
                organization_id=organization_id,
                workflow_run_id=workflow.id,
                expected_state=WorkflowState.PUBLISHING,
                target_state=WorkflowState.PUBLISHED,
                output_payload={"provider": "youtube", "publisher_connection_id": str(attempt.publisher_connection_id),
                                "external_video_id": video_id, "external_url": video_url, **verified},
                trace_id=uuid.uuid4().hex,
            )
        )
    else:
        session.commit()
    return {"publication_attempt_id": str(attempt.id), "state": attempt.state, "external_url": video_url}


@router.post("/youtube/publication-attempts/{publication_attempt_id}/confirm-expired")
def confirm_expired_youtube_publication(
    publication_attempt_id: uuid.UUID, request: ConfirmExpiredPublicationRequest,
    identity: VerifiedIdentity = Depends(require_identity), session: Session = Depends(get_session),
) -> dict[str, str]:
    try:
        AuthorizeOrganization(SqlAlchemyOrganizationMembershipRepository(session)).require(
            identity.subject, request.organization_id, Permission.PUBLISH_EXECUTE, identity.email,
        )
    except PermissionError:
        raise HTTPException(403, "Organization permission denied") from None
    note = request.evidence_note.strip()
    if len(note) < 20:
        raise HTTPException(422, "Describe how the Studio video was matched to this export.")
    attempt = _publication_attempt_for_update(session, publication_attempt_id, request.organization_id)
    if attempt is None:
        raise HTTPException(404, "Publication attempt not found.")
    workflow = session.get(WorkflowRun, attempt.workflow_run_id)
    if not workflow or workflow.input_payload.get("production_intake") is not True:
        raise HTTPException(404, "Publication attempt not found.")
    if attempt.state == "succeeded" and workflow.state == WorkflowState.PUBLISHED and attempt.external_video_id == request.video_id:
        return {"publication_attempt_id": str(attempt.id), "state": attempt.state, "external_url": attempt.external_url}
    if (workflow.state != WorkflowState.PUBLISHING or attempt.state != "uploading"
            or attempt.failure_code != UPLOAD_SESSION_EXPIRED or attempt.external_video_id or attempt.lease_token):
        raise HTTPException(409, "The publication does not have an expired upload awaiting reconciliation.")
    step = session.scalar(select(WorkflowStep).where(
        WorkflowStep.workflow_run_id == workflow.id,
        WorkflowStep.step_key == f"{UPLOAD_SESSION_STEP}:{attempt.id}",
        WorkflowStep.state == "expired",
    ))
    if step is None:
        raise HTTPException(409, "The expired upload receipt is missing.")
    try:
        artifact = SqlAlchemyWorkflowProgressionRepository(session)._approved_artifact_payload(workflow)
        _require_saved_upload_artifact(step, artifact)
        verified = _verify_production_video(session, attempt, request.organization_id, request.video_id)
    except (YouTubePublicationUnverified, LookupError, ValueError, RuntimeError, OSError):
        raise HTTPException(409, "YouTube or the saved export could not confirm this reconciliation.") from None
    return _finish_publication_attempt(
        session, attempt, workflow, request.organization_id, request.video_id,
        f"https://www.youtube.com/watch?v={request.video_id}",
        {**verified, "reconciliation": {
            "source": "operator_studio_match", "actor": identity.subject, "note": note,
            "artifact_sha256": artifact["checksum_sha256"], "recorded_at": datetime.now(UTC).isoformat(),
        }},
    )


def _require_saved_upload_artifact(step: WorkflowStep, artifact: dict) -> None:
    receipt = step.output_payload
    if (receipt.get("artifact_id"), receipt.get("checksum"), receipt.get("byte_size")) != (
        artifact["asset_id"], artifact["checksum_sha256"], artifact["byte_size"],
    ):
        raise WorkflowStateConflict("Saved upload does not match the approved export")


class RecheckYouTubeProcessingRequest(BaseModel):
    organization_id: uuid.UUID


@router.post("/youtube/publication-attempts/{publication_attempt_id}/recheck-processing")
def recheck_youtube_processing(
    publication_attempt_id: uuid.UUID, request: RecheckYouTubeProcessingRequest,
    identity: VerifiedIdentity = Depends(require_identity), session: Session = Depends(get_session),
) -> dict[str, str]:
    organization_id = request.organization_id
    try:
        AuthorizeOrganization(SqlAlchemyOrganizationMembershipRepository(session)).require(
            identity.subject, organization_id, Permission.PUBLISH_EXECUTE, identity.email,
        )
    except PermissionError:
        raise HTTPException(403, "Organization permission denied") from None
    attempt = _publication_attempt_for_update(session, publication_attempt_id, organization_id)
    workflow = session.get(WorkflowRun, attempt.workflow_run_id) if attempt else None
    if not workflow or workflow.input_payload.get("production_intake") is not True:
        raise HTTPException(404, "Publication attempt not found.")
    if attempt.state == "succeeded" and workflow.state == WorkflowState.PUBLISHED:
        return {"publication_attempt_id": str(attempt.id), "state": attempt.state, "external_url": attempt.external_url}
    if (workflow.state != WorkflowState.PUBLISHING or attempt.state != "uploading"
            or attempt.failure_code != YOUTUBE_PROCESSING_FAILED or not attempt.external_video_id or attempt.lease_token):
        raise HTTPException(409, "Publication is not awaiting a processing recheck.")
    receipt = session.scalar(select(WorkflowStep).where(
        WorkflowStep.workflow_run_id == workflow.id,
        WorkflowStep.step_key == f"{UPLOAD_SESSION_STEP}:{attempt.id}", WorkflowStep.state == "recorded",
    ))
    if receipt is None:
        raise HTTPException(409, "The saved upload receipt is missing.")
    video_id = attempt.external_video_id
    try:
        artifact = SqlAlchemyWorkflowProgressionRepository(session)._approved_artifact_payload(workflow)
        _require_saved_upload_artifact(receipt, artifact)
        verified = _verify_production_video(session, attempt, organization_id, video_id)
    except (YouTubePublicationUnverified, LookupError, ValueError, RuntimeError, OSError):
        raise HTTPException(409, "YouTube has not confirmed successful processing for this upload.") from None
    return _finish_publication_attempt(
        session, attempt, workflow, organization_id, video_id, f"https://www.youtube.com/watch?v={video_id}",
        {**verified, "reconciliation": {"source": "operator_processing_recheck", "actor": identity.subject,
                                        "artifact_sha256": artifact["checksum_sha256"],
                                        "recorded_at": datetime.now(UTC).isoformat()}},
    )


def _saved_youtube_upload_url(step: WorkflowStep, artifact: dict) -> str:
    _require_saved_upload_artifact(step, artifact)
    url = PublisherTokenCipher.for_upload_sessions().decrypt(step.output_payload["encrypted_url"])
    validate_upload_session_url(url)
    return url


def reconcile_one_production_publication(session: Session) -> bool:
    """Verify one saved video ID. This path has no upload side effect."""
    now = datetime.now(UTC)
    row = session.execute(
        select(PublicationAttempt, WorkflowRun, VideoProject.organization_id, WorkflowStep)
        .join(WorkflowRun, WorkflowRun.id == PublicationAttempt.workflow_run_id)
        .join(VideoProject, VideoProject.id == WorkflowRun.project_id)
        .outerjoin(WorkflowStep, (WorkflowStep.workflow_run_id == WorkflowRun.id) & (
            WorkflowStep.step_key == literal(f"{UPLOAD_SESSION_STEP}:") + cast(PublicationAttempt.id, String)
        ))
        .where(
            WorkflowRun.input_payload["production_intake"].astext == "true",
            WorkflowRun.state == WorkflowState.PUBLISHING,
            PublicationAttempt.state == "uploading",
            or_(PublicationAttempt.failure_code.is_(None), PublicationAttempt.failure_code != YOUTUBE_PROCESSING_FAILED),
            or_(
                PublicationAttempt.failure_code.in_({"UPLOAD_RECONCILIATION_REQUIRED", YOUTUBE_PROCESSING})
                & PublicationAttempt.external_video_id.is_not(None),
                (WorkflowStep.state == "recorded") & or_(
                    WorkflowStep.output_payload["next_probe_at"].astext.is_(None),
                    cast(WorkflowStep.output_payload["next_probe_at"].astext, DateTime(timezone=True)) <= now,
                ),
            ),
            or_(PublicationAttempt.lease_expires_at.is_(None), PublicationAttempt.lease_expires_at <= now),
        )
        .order_by(PublicationAttempt.updated_at, PublicationAttempt.id)
        .limit(1)
        .with_for_update(of=PublicationAttempt, skip_locked=True)
    ).first()
    if row is None:
        return False
    attempt, workflow, org_id, upload_session = row
    video_id = attempt.external_video_id
    try:
        credentials = _production_connection_token(session, attempt, org_id)
        if not video_id:
            receipt = upload_session.output_payload
            artifact = SqlAlchemyWorkflowProgressionRepository(session)._approved_artifact_payload(workflow)
            video_id = query_upload_video_id(
                requests, url=_saved_youtube_upload_url(upload_session, artifact),
                access_token=credentials[1], byte_size=receipt["byte_size"],
            )
            attempt.external_video_id = video_id
            attempt.external_url = f"https://www.youtube.com/watch?v={video_id}"
        verified = _verify_production_video(session, attempt, org_id, video_id, credentials=credentials)
    except YouTubeUploadSessionExpired:
        upload_session.state = "expired"
        attempt.lease_token = None
        attempt.lease_expires_at = None
        attempt.failure_code = UPLOAD_SESSION_EXPIRED
        session.commit()
        return True
    except (YouTubePublicationUnverified, LookupError, ValueError, RuntimeError, OSError) as exc:
        # Cooldown is per attempt; the upload worker cannot use this reservation.
        attempt.lease_token = None
        attempt.failure_code = exc.reason if isinstance(exc, YouTubePublicationUnverified) else "UPLOAD_RECONCILIATION_REQUIRED"
        # Leave incomplete sessions available for the Redis worker to reclaim.
        # A cooldown on this read-only poll is stored independently of its lease.
        if upload_session is not None and not attempt.external_video_id:
            upload_session.output_payload = {
                **upload_session.output_payload, "next_probe_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
            }
            attempt.lease_expires_at = None
        else:
            attempt.lease_expires_at = datetime.now(UTC) + timedelta(minutes=5)
        session.commit()
        return True
    try:
        _finish_publication_attempt(
            session, attempt, workflow, org_id, video_id, f"https://www.youtube.com/watch?v={video_id}", verified,
        )
    except HTTPException as exc:
        if exc.status_code != 409:
            raise
        attempt.failure_code = "UPLOAD_RECONCILIATION_REQUIRED"
        attempt.lease_token = None
        attempt.lease_expires_at = datetime.now(UTC) + timedelta(minutes=5)
        session.commit()
    return True


@router.post("/youtube/publication-attempts/{publication_attempt_id}/complete")
def complete_youtube_publication_attempt(publication_attempt_id: uuid.UUID, request: CompletePublicationAttemptRequest, identity: VerifiedIdentity = Depends(require_identity), session: Session = Depends(get_session)) -> dict[str, str]:
    try:
        _require_publisher_identity(identity)
        video_id, video_url = _validate_youtube_video_result(request.video_id, request.video_url)
        attempt = _publication_attempt_for_update(session, publication_attempt_id, request.organization_id)
        if attempt is None or attempt.publisher_connection_id != request.publisher_connection_id:
            raise LookupError()
        workflow = session.get(WorkflowRun, attempt.workflow_run_id)
        _require_attempt_lease(attempt, request.lease_token)
        verified = {}
        if workflow is not None and (workflow.input_payload or {}).get("production_intake") is True:
            if attempt.state != "uploading" or workflow.state != WorkflowState.PUBLISHING:
                raise _AttemptLeaseInvalid()
            if attempt.external_video_id and attempt.external_video_id != video_id:
                raise ValueError("Attempt already refers to another YouTube video")
            try:
                verified = _verify_production_video(session, attempt, request.organization_id, video_id)
            except (YouTubePublicationUnverified, LookupError, RuntimeError, OSError) as exc:
                attempt.external_video_id = video_id
                attempt.external_url = video_url
                attempt.failure_code = exc.reason if isinstance(exc, YouTubePublicationUnverified) else "UPLOAD_RECONCILIATION_REQUIRED"
                if attempt.failure_code == YOUTUBE_PROCESSING_FAILED:
                    attempt.lease_token = None
                    attempt.lease_expires_at = None
                session.commit()
                raise HTTPException(409, detail={"code": "YOUTUBE_PUBLICATION_UNVERIFIED"}) from None
        return _finish_publication_attempt(
            session, attempt, workflow, request.organization_id, video_id, video_url, verified,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Publisher service identity is not authorized") from exc
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Publication attempt not found") from exc
    except _AttemptLeaseInvalid as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"code": "PUBLICATION_ATTEMPT_LEASE_INVALID"}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="YouTube publish result is invalid") from exc


@router.post("/youtube/publication-attempts/{publication_attempt_id}/fail")
def fail_youtube_publication_attempt(publication_attempt_id: uuid.UUID, request: FailPublicationAttemptRequest, identity: VerifiedIdentity = Depends(require_identity), session: Session = Depends(get_session)) -> dict[str, str]:
    try:
        _require_publisher_identity(identity)
        _validate_failure_code(request.failure_code)
        attempt = _publication_attempt_for_update(session, publication_attempt_id, request.organization_id)
        if attempt is None or attempt.publisher_connection_id != request.publisher_connection_id:
            raise LookupError()
        _require_attempt_lease(attempt, request.lease_token)
        if attempt.state == "uploading":
            workflow = session.get(WorkflowRun, attempt.workflow_run_id)
            if workflow and (workflow.input_payload or {}).get("production_intake") is True:
                if attempt.failure_code not in {YOUTUBE_PROCESSING, YOUTUBE_PROCESSING_FAILED}:
                    attempt.failure_code = "UPLOAD_RECONCILIATION_REQUIRED"
                session.commit()
                return {"publication_attempt_id": str(attempt.id), "state": attempt.state}
        attempt.state = "failed"
        attempt.failure_code = request.failure_code
        attempt.lease_token = None
        attempt.lease_expires_at = None
        _transition_initial_attempt_failure(session, attempt, request.organization_id, request.failure_code)
        return {"publication_attempt_id": str(attempt.id), "state": attempt.state}
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Publisher service identity is not authorized") from exc
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Publication attempt not found") from exc
    except _AttemptLeaseInvalid as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"code": "PUBLICATION_ATTEMPT_LEASE_INVALID"}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Publisher failure result is invalid") from exc


@router.post("/youtube/publication-attempts/{publication_attempt_id}/fail-terminal")
def fail_youtube_publication_attempt_terminal(publication_attempt_id: uuid.UUID, request: FailPublicationAttemptTerminalRequest, identity: VerifiedIdentity = Depends(require_identity), session: Session = Depends(get_session)) -> dict[str, str]:
    """Record a worker-exhausted retry without reopening the failed workflow."""
    try:
        _require_publisher_identity(identity)
        _validate_failure_code(request.failure_code)
        attempt = _publication_attempt_for_update(session, publication_attempt_id, request.organization_id)
        if attempt is None:
            raise LookupError()
        if attempt.state == "succeeded":
            raise _AttemptAlreadyFinalized()
        if attempt.state == "claimed" and attempt.lease_expires_at and attempt.lease_expires_at > datetime.now(UTC):
            raise _AttemptLeaseActive()
        if attempt.state == "uploading":
            if attempt.failure_code not in {UPLOAD_SESSION_EXPIRED, YOUTUBE_PROCESSING, YOUTUBE_PROCESSING_FAILED}:
                attempt.failure_code = "UPLOAD_RECONCILIATION_REQUIRED"
            session.commit()
            return {"publication_attempt_id": str(attempt.id), "state": attempt.state}
        attempt.state = "failed"
        attempt.failure_code = request.failure_code
        attempt.lease_token = None
        attempt.lease_expires_at = None
        _transition_initial_attempt_failure(session, attempt, request.organization_id, request.failure_code)
        return {"publication_attempt_id": str(attempt.id), "state": attempt.state}
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Publisher service identity is not authorized") from exc
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Publication attempt not found") from exc
    except _AttemptAlreadyFinalized as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"code": "PUBLICATION_ATTEMPT_ALREADY_FINALIZED"}) from exc
    except _AttemptLeaseActive as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"code": "PUBLICATION_ATTEMPT_LEASE_ACTIVE"}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Publisher failure result is invalid") from exc


@router.post("/youtube/publish-manifests/{workflow_run_id}/complete")
def complete_youtube_publish(workflow_run_id: uuid.UUID, request: CompleteYouTubePublishRequest, identity: VerifiedIdentity = Depends(require_identity), session: Session = Depends(get_session)) -> dict[str, str]:
    """Persist an external YouTube result through the canonical state transition."""
    try:
        _require_publisher_identity(identity)
        workflow = session.scalar(select(WorkflowRun).join(VideoProject).where(
            WorkflowRun.id == workflow_run_id, VideoProject.organization_id == request.organization_id,
        ))
        if workflow and (workflow.input_payload or {}).get("production_intake") is True:
            raise HTTPException(409, "Production requires a leased publication attempt.")
        video_id, video_url = _validate_youtube_video_result(request.video_id, request.video_url)
        publish = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_run_id == workflow_run_id, WorkflowStep.step_key == "publish"))
        payload = publish.output_payload if publish and isinstance(publish.output_payload, dict) else {}
        if payload.get("publisher_connection_id") != str(request.publisher_connection_id):
            raise LookupError()
        result = AdvanceWorkflow(SqlAlchemyWorkflowProgressionRepository(session)).execute(
            AdvanceWorkflowCommand(organization_id=request.organization_id, workflow_run_id=workflow_run_id, expected_state=WorkflowState.PUBLISHING, target_state=WorkflowState.PUBLISHED, output_payload={"provider": "youtube", "publisher_connection_id": str(request.publisher_connection_id), "external_video_id": video_id, "external_url": video_url}, trace_id=uuid.uuid4().hex)
        )
        return {"workflow_run_id": str(result.workflow_run_id), "state": result.state.value}
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Publisher service identity is not authorized") from exc
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Publish handoff not found") from exc
    except WorkflowStateConflict as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Publish handoff is no longer active") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="YouTube publish result is invalid") from exc


@router.post("/youtube/publish-manifests/{workflow_run_id}/fail")
def fail_youtube_publish(workflow_run_id: uuid.UUID, request: FailYouTubePublishRequest, identity: VerifiedIdentity = Depends(require_identity), session: Session = Depends(get_session)) -> dict[str, str]:
    """Record terminal publisher failure without exposing provider error details."""
    try:
        _require_publisher_identity(identity)
        workflow = session.scalar(select(WorkflowRun).join(VideoProject).where(
            WorkflowRun.id == workflow_run_id, VideoProject.organization_id == request.organization_id,
        ))
        if workflow and (workflow.input_payload or {}).get("production_intake") is True:
            raise HTTPException(409, "Production requires a leased publication attempt.")
        if not request.failure_code.isupper() or len(request.failure_code) > 96:
            raise ValueError()
        publish = session.scalar(select(WorkflowStep).where(WorkflowStep.workflow_run_id == workflow_run_id, WorkflowStep.step_key == "publish"))
        payload = publish.output_payload if publish and isinstance(publish.output_payload, dict) else {}
        if payload.get("publisher_connection_id") != str(request.publisher_connection_id):
            raise LookupError()
        result = AdvanceWorkflow(SqlAlchemyWorkflowProgressionRepository(session)).execute(AdvanceWorkflowCommand(organization_id=request.organization_id, workflow_run_id=workflow_run_id, expected_state=WorkflowState.PUBLISHING, target_state=WorkflowState.FAILED, output_payload={"provider": "youtube", "failure_code": request.failure_code}, trace_id=uuid.uuid4().hex))
        return {"workflow_run_id": str(result.workflow_run_id), "state": result.state.value}
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Publisher service identity is not authorized") from exc
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Publish handoff not found") from exc
    except WorkflowStateConflict as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Publish handoff is no longer active") from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Publisher failure result is invalid") from exc


class _AttemptLeaseActive(Exception):
    pass


class _AttemptAlreadyFinalized(Exception):
    pass


class _AttemptReconciling(Exception):
    pass


class _AttemptLeaseInvalid(Exception):
    pass


def _publication_attempt_for_update(session: Session, publication_attempt_id: uuid.UUID, organization_id: uuid.UUID) -> PublicationAttempt | None:
    return session.scalar(
        select(PublicationAttempt)
        .join(WorkflowRun, WorkflowRun.id == PublicationAttempt.workflow_run_id)
        .join(VideoProject, VideoProject.id == WorkflowRun.project_id)
        .where(PublicationAttempt.id == publication_attempt_id, VideoProject.organization_id == organization_id)
        .with_for_update()
    )


def _require_attempt_lease(attempt: PublicationAttempt, lease_token: str) -> None:
    now = datetime.now(UTC)
    if (
        attempt.state not in {"claimed", "uploading"}
        or not attempt.lease_token
        or not hmac.compare_digest(attempt.lease_token, lease_token)
        or attempt.lease_expires_at is None
        or attempt.lease_expires_at <= now
    ):
        raise _AttemptLeaseInvalid()


def _validate_failure_code(failure_code: str) -> None:
    if not failure_code.isupper() or len(failure_code) > 96:
        raise ValueError()


def _transition_initial_attempt_failure(session: Session, attempt: PublicationAttempt, organization_id: uuid.UUID, failure_code: str) -> None:
    workflow = session.get(WorkflowRun, attempt.workflow_run_id)
    if workflow is not None and workflow.state == WorkflowState.PUBLISHING.value:
        AdvanceWorkflow(SqlAlchemyWorkflowProgressionRepository(session)).execute(
            AdvanceWorkflowCommand(
                organization_id=organization_id,
                workflow_run_id=workflow.id,
                expected_state=WorkflowState.PUBLISHING,
                target_state=WorkflowState.FAILED,
                output_payload={"provider": "youtube", "failure_code": failure_code},
                trace_id=uuid.uuid4().hex,
            )
        )
    else:
        session.commit()


def _issue_youtube_manifest(session: Session, workflow: WorkflowRun, organization_id: uuid.UUID, publisher_connection_id: uuid.UUID) -> YouTubePublishManifest:
    from app.application.delegated_publication import delegated_publication_step

    delegated = delegated_publication_step(session, workflow) if workflow.input_payload.get("publication_delegate") else None
    approval = session.scalar(
        select(PublishApproval).where(
            PublishApproval.workflow_run_id == workflow.id,
            PublishApproval.decision == "approved",
        )
    )
    if approval is None and delegated is None:
        raise LookupError()
    export_id = approval.export_asset_id if approval else uuid.UUID(delegated.output_payload["artifact_id"])
    artifact = session.scalar(
        select(MediaAsset).where(
            MediaAsset.id == export_id,
            MediaAsset.organization_id == organization_id,
            MediaAsset.workflow_run_id == workflow.id,
            MediaAsset.media_kind == "final_export",
        )
    )
    if artifact is None:
        raise LookupError()
    if approval is not None and delegated is None:
        try:
            artifact = verify_approved_export_for_publish(
                session,
                workflow,
                organization_id,
                lock_approval=False,
                preloaded_approval=approval,
                preloaded_asset=artifact,
            )
        except WorkflowStateConflict as exc:
            raise OverlayUploadVerificationError("Approved export is stale or superseded") from exc
    connection = session.scalar(
        select(PublisherConnection).where(
            PublisherConnection.id == publisher_connection_id,
            PublisherConnection.organization_id == organization_id,
            PublisherConnection.provider == "youtube",
            PublisherConnection.status == "active",
        )
    )
    project = session.get(VideoProject, workflow.project_id)
    if connection is None or project is None:
        raise LookupError()
    if delegated is not None:
        preview = PrivateObjectPreviewIssuer.from_env().issue_final_export(workflow_run_id=workflow.id, object_key=artifact.object_key)
        token = YouTubeAccessTokenRefresher(requests, PublisherTokenCipher.from_env(), YouTubePublisherSettings.from_env()).refresh(connection.encrypted_refresh_token)
        return YouTubePublishManifest(
            workflow_run_id=workflow.id, publisher_connection_id=connection.id,
            **delegated.output_payload["metadata"],
            artifact_download_url=preview.download_url, artifact_expires_in_seconds=preview.expires_in_seconds,
            artifact_byte_size=artifact.byte_size, artifact_checksum_sha256=artifact.checksum_sha256,
            access_token=token.value, access_token_expires_in_seconds=token.expires_in_seconds,
        )
    # Resolve canonical metadata before invoking any legacy fallback generator.
    script_narration = ""
    intel_step = session.scalar(
        select(WorkflowStep).where(
            WorkflowStep.workflow_run_id == workflow.id,
            WorkflowStep.step_key.in_(["intelligence", "storyboard", "script"])
        ).order_by(WorkflowStep.created_at.desc())
    )
    if intel_step and isinstance(intel_step.output_payload, dict):
        payload = intel_step.output_payload
        if "script" in payload and isinstance(payload["script"], str) and payload["script"].strip():
            script_narration = payload["script"].strip()
        elif "scenes" in payload and isinstance(payload["scenes"], list):
            lines = [str(s.get("narration", "")).strip() for s in payload["scenes"] if isinstance(s, dict) and s.get("narration")]
            script_narration = "\n".join([line for line in lines if line]).strip()

    try:
        from app.domain.caption_policy import build_high_converting_description, build_topic_hashtags
        from app.domain.publish_metadata import (
            append_required_attribution,
            legacy_seo_to_publish_metadata,
            resolve_publish_metadata,
        )
    except ImportError:
        from worker.domain.caption_policy import build_high_converting_description, build_topic_hashtags
        from worker.domain.publish_metadata import (
            append_required_attribution,
            legacy_seo_to_publish_metadata,
            resolve_publish_metadata,
        )
    prompt_manifest = workflow.prompt_manifest or {} if workflow else {}
    seo_data = prompt_manifest.get("seo_tags_metadata") or {}
    if not isinstance(seo_data, dict):
        seo_data = {}
    if prompt_manifest.get("description") and isinstance(prompt_manifest.get("description"), str) and len(prompt_manifest["description"].strip()) > 20:
        seo_data["description"] = prompt_manifest["description"].strip()

    script = script_narration or prompt_manifest.get("script") or project.brief
    vi_chars = "àáảãạâầấẩẫậăằắẳẵặèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵđ"
    lang = "en" if not any(c in script.lower() for c in vi_chars) else "vi"

    content_metadata = workflow.input_payload.get("publish_metadata") if isinstance(workflow.input_payload, dict) else None
    if not isinstance(content_metadata, dict):
        content_metadata = prompt_manifest.get("publish_metadata") if isinstance(prompt_manifest, dict) else None
    if not isinstance(content_metadata, dict) and seo_data:
        content_metadata = legacy_seo_to_publish_metadata(seo_data)

    user_metadata = (
        (prompt_manifest.get("publish_metadata_user") if isinstance(prompt_manifest, dict) else None)
        or (workflow.input_payload.get("publish_metadata_user") if isinstance(workflow.input_payload, dict) else None)
    )
    resolved = resolve_publish_metadata(
        content_metadata=content_metadata,
        user_metadata=user_metadata,
        fallback={"youtube": {"title": project.title}},
    )
    if resolved.description is None:
        scenes_manifest = (
            (intel_step.output_payload.get("scenes") if intel_step and isinstance(intel_step.output_payload, dict) else None)
            or prompt_manifest.get("scenes")
        )
        brief_val = getattr(project, "brief", None) or prompt_manifest.get("brief")
        channel_handle_val = prompt_manifest.get("channel_handle") or seo_data.get("channel_handle") or "@GocChiemNghiem"

        fallback_description = build_high_converting_description(
            title=project.title,
            script=script,
            seo_data=seo_data,
            language=lang,
            scenes=scenes_manifest if isinstance(scenes_manifest, list) else None,
            brief=brief_val,
            channel_handle=channel_handle_val,
        )
        resolved = resolve_publish_metadata(
            content_metadata=content_metadata,
            user_metadata=user_metadata,
            fallback={"youtube": {
                "title": project.title,
                "description": fallback_description,
                "hashtags": build_topic_hashtags(project.title, script, seo_data, lang),
            }},
        )

    base_desc = resolved.description.value if resolved.description else ""
    if resolved.hashtags and resolved.hashtags.value:
        tags_to_append = [
            tag for tag in resolved.hashtags.value
            if tag.lower() not in base_desc.lower()
        ]
        if tags_to_append:
            tags_suffix = " ".join(tags_to_append)
            base_desc = f"{base_desc.rstrip()}\n\n{tags_suffix}" if base_desc else tags_suffix

    music = prompt_manifest.get("music_attribution") or seo_data.get("music_attribution") or seo_data.get("bgm_info") or seo_data.get("selected_music")
    rich_description, attribution_issues = append_required_attribution(base_desc, music)
    for issue in [*resolved.issues, *attribution_issues]:
        _bg_logger.warning("publish metadata %s (%s): %s", issue.code, issue.field, issue.message)

    # Check if a scheduled publish timestamp was recorded in the publish step payload
    publish_step = session.scalar(
        select(WorkflowStep).where(
            WorkflowStep.workflow_run_id == workflow.id,
            WorkflowStep.step_key == "publish",
        )
    )
    scheduled_at_iso = None
    if publish_step and isinstance(publish_step.output_payload, dict):
        scheduled_at_iso = publish_step.output_payload.get("scheduled_at_iso")

    preview = PrivateObjectPreviewIssuer.from_env().issue_final_export(workflow_run_id=workflow.id, object_key=artifact.object_key)
    token = YouTubeAccessTokenRefresher(requests, PublisherTokenCipher.from_env(), YouTubePublisherSettings.from_env()).refresh(connection.encrypted_refresh_token)
    return YouTubePublishManifest(
        workflow_run_id=workflow.id,
        publisher_connection_id=connection.id,
        title=(resolved.title.value if resolved.title else project.title)[:100],
        description=rich_description[:5000],
        tags=resolved.tags.value if resolved.tags else [],
        hashtags=resolved.hashtags.value if resolved.hashtags else [],
        pinned_comment=resolved.pinned_comment.value if resolved.pinned_comment else None,
        metadata_sources={
            "title": resolved.title.source if resolved.title else "channel_default",
            "description": resolved.description.source if resolved.description else "channel_default",
            "hashtags": resolved.hashtags.source if resolved.hashtags else "channel_default",
            "tags": resolved.tags.source if resolved.tags else "channel_default",
        },
        artifact_download_url=preview.download_url,
        artifact_expires_in_seconds=preview.expires_in_seconds,
        artifact_byte_size=artifact.byte_size,
        artifact_checksum_sha256=artifact.checksum_sha256,
        access_token=token.value,
        access_token_expires_in_seconds=token.expires_in_seconds,
        scheduled_at_iso=scheduled_at_iso,
        publish_at_iso=scheduled_at_iso,
    )


def _require_publisher_identity(identity: VerifiedIdentity) -> None:
    expected_subject = (getenv("VISIONFLOW_PUBLISHER_WORKER_SUBJECT") or "").strip()
    if not expected_subject or identity.subject != expected_subject or Permission.PUBLISH_EXECUTE not in identity.scopes:
        raise PermissionError("Publisher service identity is not authorized")
