"""
Channel AI Analytics & Winning Formula Router
=============================================
Returns tenant-authorized, measured channel insights from recorded ChannelLearningMetric rows
without fabricating default counts or retention gains when data is absent.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.application.authorize_organization import AuthorizeOrganization
from app.core.oidc import VerifiedIdentity
from app.domain.authorization import Permission
from app.infrastructure.database import get_session
from app.infrastructure.membership_repository import SqlAlchemyOrganizationMembershipRepository
from app.infrastructure.models import ChannelLearningMetric
from app.routers.auth import require_identity

logger = logging.getLogger(__name__)

router = APIRouter(tags=["analytics"])


class ChannelWinningFormulaResponse(BaseModel):
    channel_handle: str
    data_status: Literal["measured", "insufficient_data"]
    total_analyzed_videos: int
    avg_completion_rate: float | None
    recommended_genre: str | None
    recommended_duration_sec: int | None
    recommended_voice: str | None
    recommended_voice_rate: float | None
    recommended_voice_pitch: int | None
    recommended_bgm_mood: str | None
    recommended_peak_slots: list[str]
    insights_summary: str
    retention_gain_percent: int | None


@router.get("/organizations/{organization_id}/channel-insights", response_model=ChannelWinningFormulaResponse)
def get_channel_insights(
    organization_id: uuid.UUID,
    channel_handle: str = Query(default="@GocChiemNghiem"),
    identity: VerifiedIdentity = Depends(require_identity),
    session: Session = Depends(get_session),
) -> Any:
    """Return measured analytics summary for an authorized organization's channel."""
    try:
        AuthorizeOrganization(SqlAlchemyOrganizationMembershipRepository(session)).require(
            identity.subject, organization_id, Permission.WORKFLOW_VIEW, identity.email
        )
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Organization permission denied",
        ) from exc

    stmt = (
        select(ChannelLearningMetric)
        .where(
            ChannelLearningMetric.organization_id == organization_id,
            ChannelLearningMetric.channel_handle == channel_handle,
        )
        .order_by(ChannelLearningMetric.created_at.desc())
        .limit(20)
    )
    records = session.execute(stmt).scalars().all()
    total_videos = len(records)

    if total_videos == 0:
        return ChannelWinningFormulaResponse(
            channel_handle=channel_handle,
            data_status="insufficient_data",
            total_analyzed_videos=0,
            avg_completion_rate=None,
            recommended_genre=None,
            recommended_duration_sec=None,
            recommended_voice=None,
            recommended_voice_rate=None,
            recommended_voice_pitch=None,
            recommended_bgm_mood=None,
            recommended_peak_slots=[],
            insights_summary="Chưa có dữ liệu hiệu suất thực tế được ghi nhận cho kênh này.",
            retention_gain_percent=None,
        )

    avg_completion_rate = round(
        sum(float(r.completion_rate) for r in records) / total_videos,
        4,
    )
    formula = records[0].ai_winning_formula if isinstance(records[0].ai_winning_formula, dict) else {}

    def _opt_str(key: str) -> str | None:
        val = formula.get(key)
        return val if isinstance(val, str) and val else None

    def _opt_int(key: str) -> int | None:
        val = formula.get(key)
        return val if isinstance(val, int) and not isinstance(val, bool) else None

    def _opt_float(key: str) -> float | None:
        val = formula.get(key)
        return float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else None

    raw_slots = formula.get("recommended_peak_slots")
    peak_slots = [str(s) for s in raw_slots] if isinstance(raw_slots, list) else []

    return ChannelWinningFormulaResponse(
        channel_handle=channel_handle,
        data_status="measured",
        total_analyzed_videos=total_videos,
        avg_completion_rate=avg_completion_rate,
        recommended_genre=_opt_str("recommended_genre"),
        recommended_duration_sec=_opt_int("recommended_duration_sec"),
        recommended_voice=_opt_str("recommended_voice"),
        recommended_voice_rate=_opt_float("recommended_voice_rate"),
        recommended_voice_pitch=_opt_int("recommended_voice_pitch"),
        recommended_bgm_mood=_opt_str("recommended_bgm_mood"),
        recommended_peak_slots=peak_slots,
        insights_summary=(
            f"Đã đo trên {total_videos} video của kênh {channel_handle}: "
            f"tỷ lệ xem hết trung bình {round(avg_completion_rate * 100, 1)}%."
        ),
        retention_gain_percent=_opt_int("retention_gain_percent"),
    )
