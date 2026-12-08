"""FastAPI Router for AI Video Generation, Provider Health, and Circuit Breaker Reset."""

import uuid
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.application.authorize_organization import AuthorizeOrganization
from app.application.generate_ai_video_scene import (
    GenerateAIVideoScene,
    GenerateSceneVideoCommand,
)
from app.core.credential_cipher import ProviderCredentialCipher
from app.core.oidc import VerifiedIdentity
from app.domain.ai_video_router import AIVideoRouterEngine
from app.domain.authorization import Permission
from app.infrastructure.database import get_session
from app.infrastructure.membership_repository import SqlAlchemyOrganizationMembershipRepository
from app.infrastructure.models import ProviderCredential
from app.routers.auth import require_identity

router = APIRouter(prefix="/ai-video", tags=["AI Video Generation"])

# Shared singleton router engine in memory
_router_engine = AIVideoRouterEngine(lockout_minutes=60)


def get_router_engine() -> AIVideoRouterEngine:
    return _router_engine


def _authorize(
    session: Session,
    identity: VerifiedIdentity,
    organization_id: uuid.UUID,
    permission: Permission,
) -> None:
    try:
        AuthorizeOrganization(SqlAlchemyOrganizationMembershipRepository(session)).require(
            identity.subject,
            organization_id,
            permission,
            identity.email,
        )
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Organization permission denied",
        ) from exc


class RenderSceneRequest(BaseModel):
    prompt: str = Field(..., min_length=3, max_length=2000)
    duration_seconds: int = Field(default=5, ge=1, le=30)
    aspect_ratio: str = Field(default="9:16", max_length=10)
    custom_category: Optional[str] = Field(default=None, max_length=32)
    custom_api_keys: Optional[Dict[str, str]] = Field(default=None)


class RenderSceneResponse(BaseModel):
    video_url: str
    provider_used: str
    category_used: str
    fallback_occurred: bool
    fallback_history: List[str]


class ResetProviderRequest(BaseModel):
    provider_name: str = Field(..., min_length=2, max_length=32)


@router.post("/render-scene", response_model=RenderSceneResponse)
async def render_scene_video(
    request: RenderSceneRequest,
    organization_id: uuid.UUID,
    identity: VerifiedIdentity = Depends(require_identity),
    engine: AIVideoRouterEngine = Depends(get_router_engine),
    session: Session = Depends(get_session),
) -> RenderSceneResponse:
    """Generate an AI video scene clip with automatic provider routing, scoped Vault key resolution, and circuit-breaker resilience."""
    _authorize(session, identity, organization_id, Permission.WORKFLOW_ADVANCE)
    resolved_keys = dict(request.custom_api_keys or {})

    # Resolve only keys owned by the authorized organization.
    try:
        cipher = ProviderCredentialCipher.from_env()
        records = session.scalars(
            select(ProviderCredential)
            .where(
                ProviderCredential.organization_id == organization_id,
                ProviderCredential.status == "active",
                ProviderCredential.provider.in_(("fal", "replicate", "kling", "runway", "luma", "minimax")),
            )
            .order_by(ProviderCredential.priority)
        ).all()

        for rec in records:
            if rec.provider not in resolved_keys:
                try:
                    resolved_keys[rec.provider] = cipher.decrypt(rec.secret_ciphertext)
                except Exception:
                    pass
    except Exception:
        pass

    use_case = GenerateAIVideoScene(engine)
    result = await use_case.execute(
        GenerateSceneVideoCommand(
            prompt=request.prompt,
            duration_seconds=request.duration_seconds,
            aspect_ratio=request.aspect_ratio,
            custom_category=request.custom_category,
            custom_api_keys=resolved_keys,
        )
    )
    return RenderSceneResponse(
        video_url=result.video_url,
        provider_used=result.provider_used,
        category_used=result.category_used,
        fallback_occurred=result.fallback_occurred,
        fallback_history=result.fallback_history,
    )


@router.get("/providers/health")
def get_providers_health(
    organization_id: uuid.UUID,
    identity: VerifiedIdentity = Depends(require_identity),
    engine: AIVideoRouterEngine = Depends(get_router_engine),
    session: Session = Depends(get_session),
) -> Dict[str, dict]:
    """Get real-time health, failures, and circuit-breaker status of all registered AI Video providers."""
    _authorize(session, identity, organization_id, Permission.WORKFLOW_VIEW)
    return engine.get_all_health_statuses()


@router.post("/providers/reset")
def reset_provider_health(
    request: ResetProviderRequest,
    organization_id: uuid.UUID,
    identity: VerifiedIdentity = Depends(require_identity),
    engine: AIVideoRouterEngine = Depends(get_router_engine),
    session: Session = Depends(get_session),
) -> dict:
    """Manually reset circuit breaker for a provider after topping up API credits."""
    _authorize(session, identity, organization_id, Permission.CREDENTIAL_MANAGE)
    engine.reset_provider(request.provider_name)
    return {"message": f"Successfully reset provider '{request.provider_name}'", "status": "ok"}
