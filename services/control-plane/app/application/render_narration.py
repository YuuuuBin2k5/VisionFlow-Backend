"""Run optional ASR after committing a verified render export."""

import asyncio
from datetime import timedelta
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import uuid

from sqlalchemy import DateTime, cast, func, or_, select
from sqlalchemy.orm import Session

from app.infrastructure.database import get_engine
from app.infrastructure.models import RenderJob
from production.artifact_storage import get_artifact_storage
from production.blocking import run_blocking
from production.contracts import ProductionRun, ProductionRunStatus
from production.orchestrator import orchestrator
from production.quality.narration_alignment import inspect_narration
from production.remote_render import narration_matches_render, try_acquire_remote_narration_slot

logger = logging.getLogger(__name__)


def process_one_render_narration(session_factory, storage_factory=get_artifact_storage) -> bool:
    if not os.getenv("VISIONFLOW_LOCAL_NARRATION_MODEL"):
        return False
    work = RenderJob.render_spec_json["narration_review_work"]
    state = work["state"].astext
    lease = cast(work["lease_until"].astext, DateTime(timezone=True))
    with session_factory() as db:
        if not try_acquire_remote_narration_slot(db):
            return False
        now = db.scalar(select(func.clock_timestamp()))
        if db.scalar(select(RenderJob.id).where(state == "running", lease > now).limit(1)):
            return False
        job = db.scalar(select(RenderJob).where(
            RenderJob.status == "COMPLETED", or_(state == "pending", (state == "running") & (lease <= now)),
        ).order_by(RenderJob.completed_at, RenderJob.id).limit(1).with_for_update(skip_locked=True))
        if job is None:
            return False
        job_id = job.id
        snapshot = ProductionRun.model_validate(job.render_spec_json["run_snapshot"])
        request = job.render_spec_json["narration_review_work"]
        if snapshot.status == ProductionRunStatus.CANCELLED or not narration_matches_render(request, snapshot):
            job.render_spec_json = {**job.render_spec_json, "narration_review_work": {"state": "done"}}
            db.commit()
            return True
        token = uuid.uuid4().hex
        job.render_spec_json = {**job.render_spec_json, "narration_review_work": {
            **request, "state": "running", "token": token,
            "lease_until": (now + timedelta(minutes=5)).isoformat(),
        }}
        db.commit()

    report = snapshot.quality_report
    artifact = snapshot.render_artifact
    if not report or not artifact or not artifact.storage_ref:
        outcome = {"status": "NOT_EVALUATED", "reason": "ARTIFACT_OR_COVERAGE_UNSUPPORTED"}
    else:
        try:
            with TemporaryDirectory(prefix="vf-narration-") as directory:
                path = Path(directory) / "final.mp4"
                storage_factory().download_to(artifact.storage_ref, path)
                outcome = inspect_narration(path, snapshot, artifact, report.details.get("render_observations", {}))
        except Exception as exc:
            logger.warning("Rendered narration analysis unavailable (%s)", type(exc).__name__)
            outcome = None
        if outcome is None:
            outcome = {"status": "NOT_EVALUATED", "reason": "LOCAL_TRANSCRIPTION_UNAVAILABLE"}

    with session_factory() as db:
        job = db.get(RenderJob, job_id, with_for_update=True)
        if not job or job.render_spec_json.get("narration_review_work", {}).get("token") != token:
            return True
        data = job.render_spec_json
        current = ProductionRun.model_validate(data["run_snapshot"])
        latest_job_id = db.scalar(select(RenderJob.id).where(RenderJob.run_id == job.run_id)
                                  .order_by(RenderJob.created_at.desc(), RenderJob.id.desc()).limit(1))
        if (job.status == "COMPLETED" and artifact and report and current.quality_report and current.render_artifact
                and latest_job_id == job_id and current.status != ProductionRunStatus.CANCELLED
                and current.review_revision == snapshot.review_revision
                and current.render_artifact.checksum_sha256 == artifact.checksum_sha256
                and current.render_artifact.storage_ref == artifact.storage_ref
                and current.quality_report.report_id == report.report_id):
            current.quality_report.details["narration_alignment"] = outcome
            for stage in current.stages:
                if stage.stage_name == "final_qc":
                    stage.output_json = current.quality_report.model_dump(mode="json")
                    stage.output_hash = orchestrator.compute_input_hash(stage.output_json)
            data = {**data, "run_snapshot": current.model_dump(mode="json")}
        job.render_spec_json = {**data, "narration_review_work": {"state": "done"}}
        db.commit()
    return True


async def run_render_narration_worker() -> None:
    while True:
        try:
            if await run_blocking(process_one_render_narration, lambda: Session(get_engine())):
                continue
        except Exception as exc:
            logger.warning("Render narration dispatch failed (%s)", type(exc).__name__)
        await asyncio.sleep(5)
