"""Transactional lease-based claiming for the monolith dubbing worker."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import DateTime, and_, cast, func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.infrastructure.models import WorkflowRun


def _is_dubbing(workflow: WorkflowRun) -> bool:
    manifest = workflow.prompt_manifest or {}
    payload = workflow.input_payload or {}
    return (manifest.get("render_mode") or payload.get("render_mode")) == "TRANSLATE_DUB"


def claim_next_dubbing_workflow(session: Session, *, worker_id: str, lease_seconds: int = 1800) -> WorkflowRun | None:
    """Atomically claim one queued/expired workflow using PostgreSQL row locks.

    Lease state lives in JSON until a dedicated operational migration is
    warranted.  ``SKIP LOCKED`` lets independent worker processes progress
    without waiting on or duplicating the same render.
    """
    now = datetime.now(timezone.utc)
    lease_expiry = WorkflowRun.input_payload['dubbing_claim']['expires_at'].astext
    rows = session.scalars(
        select(WorkflowRun)
        .where(
            ~func.coalesce(WorkflowRun.input_payload.contains({"production_intake": True}), False),
            func.coalesce(WorkflowRun.prompt_manifest['render_mode'].astext,
                          WorkflowRun.input_payload['render_mode'].astext) == 'TRANSLATE_DUB',
            or_(WorkflowRun.state == 'QUEUED', and_(
                WorkflowRun.state == 'RENDERING',
                cast(lease_expiry, DateTime(timezone=True)) <= now,
            )),
        )
        .order_by(WorkflowRun.created_at.asc())
        .with_for_update(skip_locked=True)
        .limit(1)
    ).all()
    for workflow in rows:
        if not _is_dubbing(workflow):
            continue

        target = (
            (workflow.prompt_manifest or {}).get("render_target")
            or (workflow.input_payload or {}).get("render_target")
            or "LOCAL"
        ).upper()

        import os
        is_github_runner = os.environ.get("GITHUB_ACTIONS") == "true" or os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
        if is_github_runner and target == "LOCAL":
            continue
        if not is_github_runner and target in ("MODAL", "GITHUB"):
            continue

        payload: dict[str, Any] = dict(workflow.input_payload or {})
        lease = payload.get("dubbing_claim") if isinstance(payload.get("dubbing_claim"), dict) else {}
        expires_at = lease.get("expires_at")
        expired = True
        if isinstance(expires_at, str):
            try:
                expired = datetime.fromisoformat(expires_at.replace("Z", "+00:00")) <= now
            except ValueError:
                expired = True
        if workflow.state == "RENDERING" and not expired:
            continue
        payload["dubbing_claim"] = {
            "worker_id": worker_id,
            "claimed_at": now.isoformat(),
            "expires_at": (now + timedelta(seconds=lease_seconds)).isoformat(),
            "attempt": int(lease.get("attempt", 0)) + 1,
        }
        workflow.input_payload = payload
        workflow.state = "RENDERING"
        flag_modified(workflow, "input_payload")
        session.commit()
        return workflow
    session.rollback()
    return None
