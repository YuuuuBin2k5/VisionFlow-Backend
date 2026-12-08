"""Durable handoff and idempotent post-render continuation, owned by the backend."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import logging
import mimetypes
import os
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from production.artifact_storage import get_artifact_storage
from production.contracts import ProductionRun, ProductionRunStatus, RenderArtifact
from production.remote_manifest import PortableRenderManifest, sha256_file

logger = logging.getLogger(__name__)


def remote_render_enabled() -> bool:
    return (os.getenv("VISIONFLOW_RENDER_POLICY", "").upper() in {"LOCAL_ONLY", "LOCAL_PREFERRED"}
            or os.getenv("VISIONFLOW_RENDER_TARGET", "").upper() == "REMOTE_PERSONAL_WORKER")


def build_portable_manifest(spec, job_id, storage, *, visual_receipts: dict | None = None) -> PortableRenderManifest:
    """Upload every local renderer dependency; transport never inherits local paths."""
    artifacts = []
    with tempfile.TemporaryDirectory(prefix="visionflow-handoff-") as temporary:
        def upload(source, role, receipt=None):
            source = str(source)
            path = Path(source)
            if source.startswith(("https://", "http://")):
                # Input provider URLs are ingested here, never forwarded to workers.
                import requests
                from production.source_ingest import validate_remote_url_safety
                validate_remote_url_safety(source)
                from urllib.parse import urlsplit
                path = Path(temporary) / (uuid.uuid4().hex + Path(urlsplit(source).path).suffix)
                with requests.Session() as client:
                    client.trust_env = False
                    with client.get(source, stream=True, timeout=(15, 120), allow_redirects=False) as response:
                        if response.status_code != 200:
                            logger.error("REMOTE_RENDER_INPUT_NOT_PORTABLE: HTTP download failed for %s: status %d", source, response.status_code)
                            raise ValueError(f"REMOTE_RENDER_INPUT_NOT_PORTABLE: download failed for {source} (status {response.status_code})")
                        size = 0
                        with path.open("wb") as output:
                            for chunk in response.iter_content(1024 * 1024):
                                size += len(chunk)
                                if size > 2 * 1024**3:
                                    logger.error("REMOTE_RENDER_INPUT_NOT_PORTABLE: source %s exceeded 2GB limit", source)
                                    raise ValueError("REMOTE_RENDER_INPUT_NOT_PORTABLE: file size exceeds 2GB")
                                output.write(chunk)
            if not path.is_file() or path.stat().st_size == 0:
                logger.error("REMOTE_RENDER_INPUT_NOT_PORTABLE: file not found or empty: %s (role: %s)", path, role)
                raise ValueError(f"REMOTE_RENDER_INPUT_NOT_PORTABLE: {role} asset {path} not found or empty")
            mime = {
                ".wav": "audio/wav",
                ".mp3": "audio/mpeg",
                ".ass": "text/x-ssa",
                ".m4a": "audio/mp4",
            }.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0]
            digest = sha256_file(path)
            aid = f"asset_{len(artifacts)}_{digest[:12]}"
            ref = f"visionflow/production/inputs/{digest}{path.suffix.lower()}"
            item = {"artifact_id": aid, "role": "IMAGE" if role == "VIDEO" and (mime or "").startswith("image/") else role,
                    "storage_ref": ref, "checksum_sha256": digest, "size_bytes": path.stat().st_size, "mime_type": mime}
            from production.remote_manifest import PortableArtifact
            PortableArtifact.model_validate(item)
            storage.put_file(ref, path, mime)
            artifacts.append(item)
            if receipt is not None and visual_receipts is not None:
                from production.render_rights import matching_visual_receipt

                matched = matching_visual_receipt(receipt, digest)
                if matched:
                    visual_receipts[aid] = matched
            return aid

        render_spec = {
            "duration_seconds": spec.duration_seconds, "width": spec.width, "height": spec.height, "fps": spec.fps,
            "video_sources": [{"artifact_id": upload(v["file_path"], "VIDEO", v.get("rights_receipt")),
                               "duration": v["duration"]} for v in spec.video_sources],
            "audio_sources": [upload(a, "TTS") for a in spec.audio_sources],
            "bgm_artifact_id": upload(spec.bgm_path, "MUSIC") if spec.bgm_path else None,
            "subtitles_artifact_id": upload(spec.subtitles_ass_path, "SUBTITLE") if spec.subtitles_ass_path else None,
            "bgm_volume": spec.bgm_volume, "subtitle_chunks": spec.subtitle_chunks,
            "branding_color": spec.branding_color, "is_graphic_fallback": spec.is_graphic_fallback,
            "enable_ken_burns": spec.enable_ken_burns,
        }
    return PortableRenderManifest(job_id=job_id, run_id=spec.run_id, render_spec=render_spec, artifacts=artifacts)


def _cache_remote_run(run):
    from production.repositories.run_repository import run_repository
    try:
        run_repository.update(run)
    except OSError:
        logger.warning("Local run cache unavailable for %s; PostgreSQL commit retained", run.id)
    except ValueError as exc:
        if str(exc) != 'STALE_RUN_REVISION':
            raise
        logger.warning('Newer local cache revision retained for %s; remote reads use PostgreSQL', run.id)


def _adopt_render_state(target, source):
    # Preserve the caller's stage objects: the orchestrator owns its attempt.
    for field in ('status', 'current_stage', 'review_revision', 'render_artifact',
                  'output_video_url', 'quality_report', 'quality_score', 'human_review',
                  'publication_status', 'error_message', 'provider_execution'):
        setattr(target, field, getattr(source, field))


def enqueue_remote_render(
    run: ProductionRun, *, session=None, storage=None, spec=None, retry_failed=False, authorize_dispatch=None,
):
    from app.infrastructure.database import get_engine
    from app.infrastructure.models import RenderJob
    from app.infrastructure.render_job_repository import get_render_job_repository, ACTIVE, CLAIMABLE
    from production.render_handoff import render_handoff
    from production.repositories.run_repository import run_repository
    from production.review_actions import guard_review_transaction
    from production.tenant_scope import owns, current_scope
    from production.contracts import PublicationStatus

    if not owns(run.organization_id):
        raise PermissionError('Run does not belong to the active organization')
    if run.status == ProductionRunStatus.CANCELLED:
        raise ValueError('RUN_CANCELLED: Create a new run instead of reviving cancelled work')
    storage = storage or get_artifact_storage()

    def persist(db):
        guard_review_transaction(db, run.id)
        if authorize_dispatch is not None:
            authorize_dispatch(db, run)
        latest = db.scalar(select(RenderJob).where(RenderJob.run_id == run.id)
            .order_by(RenderJob.created_at.desc(), RenderJob.id.desc()).limit(1)
            .with_for_update().execution_options(populate_existing=True))
        candidate = run.model_copy(deep=True)
        if latest:
            saved = ProductionRun.model_validate(latest.render_spec_json['run_snapshot'])
            if not owns(saved.organization_id) or saved.organization_id != run.organization_id:
                raise PermissionError('Run does not belong to the active organization')
            if saved.status == ProductionRunStatus.CANCELLED:
                raise ValueError('RUN_CANCELLED: Create a new run instead of reviving cancelled work')
            if saved.review_revision != run.review_revision or saved.editor_plan != run.editor_plan:
                raise ValueError('STALE_RENDER_INPUT: Reload the current timeline before rendering')
            input_revision = latest.render_spec_json.get('input_review_revision')
            if input_revision is None:  # Compatibility with the existing key contract.
                input_revision = int(latest.idempotency_key.rsplit(':review', 1)[1]) if ':review' in latest.idempotency_key else 0
            if latest.status in (*ACTIVE, *CLAIMABLE, 'COMPLETED') and input_revision == saved.review_revision:
                # Repeating the same command returns the original receipt. Never
                # clear the accepted artifact/approval or claim a fresh queue job.
                current = load_remote_run(run.id, db)
                db.commit()
                return latest, current, False
            if latest.status in (*ACTIVE, *CLAIMABLE):
                raise ValueError('REMOTE_RENDER_BUSY: An active render must finish or be cancelled first')
            if latest.status == 'FAILED':
                if not retry_failed:
                    raise ValueError('REMOTE_RENDER_RETRY_REQUIRED: Explicit operator retry required')
                candidate.review_revision += 1
        elif authorize_dispatch is None:
            local = run_repository.get(run.id)
            if current_scope() and local is None:
                raise ValueError('RUN_NOT_FOUND: Handoff requires an owned production run')
            if local and (local.status == ProductionRunStatus.CANCELLED or local.review_revision != run.review_revision
                          or local.editor_plan != run.editor_plan):
                raise ValueError('STALE_RENDER_INPUT: Run changed before handoff')

        plan_type = str(getattr(candidate.editor_plan, 'plan_type', '')).upper()
        if candidate.editor_plan is None or plan_type not in {'FINAL', 'FINAL_EDITOR_PLAN', 'FINAL_PLAN', 'COMPLETED'}:
            raise ValueError('REMOTE_RENDER_INPUT_NOT_PORTABLE')
        candidate_spec = spec or render_handoff.build_spec(candidate.editor_plan, candidate.id, strict_inputs=True)
        visual_receipts = {}
        manifest = build_portable_manifest(candidate_spec, uuid.uuid4(), storage, visual_receipts=visual_receipts)
        portable = manifest.persisted()
        digest_data = {k: v for k, v in portable.items() if k != 'job_id'}
        input_hash = hashlib.sha256(json.dumps(digest_data, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        candidate.status = ProductionRunStatus.WAITING_FOR_RENDER_WORKER
        candidate.current_stage = 'remote_render'
        candidate.provider_execution['render'] = 'REMOTE_PERSONAL_WORKER'
        candidate.render_artifact = candidate.output_video_url = candidate.quality_report = candidate.human_review = None
        candidate.quality_score = None
        candidate.blocker_count = 0
        from production.orchestrator import STAGE_PROGRESS_MAP
        candidate.progress_pct = STAGE_PROGRESS_MAP['render_handoff']
        candidate.publication_status = PublicationStatus.NOT_APPROVED
        candidate.error_message = None
        candidate.updated_at = datetime.now(timezone.utc)
        if authorize_dispatch is not None:
            authorize_dispatch(db, run)
        job = get_render_job_repository(db).create_job(
            job_id=manifest.job_id, run_id=candidate.id,
            spec={'manifest': portable, 'run_snapshot': candidate.model_dump(mode='json'),
                  'input_review_revision': candidate.review_revision, 'visual_rights_receipts': visual_receipts},
            input_hash=input_hash,
            idempotency_key=f'remote:{candidate.id}:{input_hash[:32]}' + (f':review{candidate.review_revision}' if candidate.review_revision else ''),
        )
        return job, candidate, True

    if session is None:
        with Session(get_engine(), expire_on_commit=False) as db:
            job, saved, created = persist(db)
    else:
        job, saved, created = persist(session)
    _adopt_render_state(run, saved)
    if created and authorize_dispatch is None:
        _cache_remote_run(saved)
    return job


def load_remote_run(run_id: str, session=None, *, include_pending_narration: bool = False) -> ProductionRun | None:
    from app.infrastructure.database import get_engine
    from app.infrastructure.models import RenderJob
    def load(db):
        job = db.scalar(select(RenderJob).where(RenderJob.run_id == run_id)
            .order_by(RenderJob.created_at.desc(), RenderJob.id.desc()).limit(1))
        if job is None or "run_snapshot" not in job.render_spec_json:
            return None
        run = ProductionRun.model_validate(job.render_spec_json["run_snapshot"])
        from production.tenant_scope import owns
        if not owns(run.organization_id):
            return None
        states = {"WAITING_FOR_WORKER": "WAITING_FOR_RENDER_WORKER", "QUEUED": "WAITING_FOR_RENDER_WORKER",
                  "RETRYING": "WAITING_FOR_RENDER_WORKER", "CLAIMED": "DOWNLOADING_RENDER_ASSETS",
                  "DOWNLOADING": "DOWNLOADING_RENDER_ASSETS", "RENDERING": "RENDERING", "UPLOADING": "UPLOADING_RENDER",
                  "FAILED": "RENDER_FAILED"}
        if job.status in states and run.status != ProductionRunStatus.CANCELLED:
            run.status = ProductionRunStatus(states[job.status])
        if job.status == "FAILED":
            run.error_message = job.error_code
        narration = job.render_spec_json.get("narration_review_work", {})
        if (include_pending_narration and job.status == "COMPLETED" and run.status != ProductionRunStatus.CANCELLED
                and narration.get("state") in {"pending", "running"}
                and narration_matches_render(narration, run)):
            run.quality_report.details["narration_alignment"] = {"status": "PENDING"}
        return run
    if session is not None:
        return load(session)
    with Session(get_engine()) as db:
        return load(db)


def cancel_remote_render(run_id: str) -> ProductionRun | None:
    from app.infrastructure.database import get_engine
    from app.infrastructure.models import RenderJob
    from app.infrastructure.render_job_repository import ACTIVE, CLAIMABLE
    from production.review_actions import guard_review_transaction
    from production.tenant_scope import owns
    from production.contracts import PublicationStatus
    with Session(get_engine()) as session:
        guard_review_transaction(session, run_id)
        jobs = session.scalars(select(RenderJob).where(RenderJob.run_id == run_id)
            .order_by(RenderJob.created_at.desc(), RenderJob.id.desc()).with_for_update()
            .execution_options(populate_existing=True)).all()
        if not jobs:
            return None
        snapshots = [ProductionRun.model_validate(job.render_spec_json['run_snapshot']) for job in jobs]
        if any(not owns(snapshot.organization_id) for snapshot in snapshots):
            raise PermissionError('Run does not belong to the active organization')
        run = snapshots[0]
        if run.status != ProductionRunStatus.CANCELLED:
            run.review_revision += 1
        run.status = ProductionRunStatus.CANCELLED
        run.publication_status = PublicationStatus.NOT_APPROVED
        run.human_review = None
        run.error_message = 'Production run cancelled by user'
        run.updated_at = datetime.now(timezone.utc)
        from app.infrastructure.production_export_repository import synchronize_production_review
        synchronize_production_review(session, run, jobs[0].id, revoking=True)
        for index, job in enumerate(jobs):
            if index == 0:
                job.render_spec_json = {**job.render_spec_json, 'run_snapshot': run.model_dump(mode='json')}
            if job.status in (*ACTIVE, *CLAIMABLE):
                data = dict(job.render_spec_json)
                data['run_snapshot'] = {**data['run_snapshot'], 'status': 'CANCELLED',
                                        'human_review': None, 'publication_status': 'NOT_APPROVED'}
                job.render_spec_json = data
                job.status = 'FAILED'
                job.retryable = False
                job.error_code = 'RUN_CANCELLED'
                job.failed_at = datetime.now(timezone.utc)
                job.lease_expires_at = None
        session.commit()
    _cache_remote_run(run)
    return run


def try_acquire_remote_narration_slot(session: Session) -> bool:
    """Serialize ASR lease claims in the shared Control Plane database."""
    return bool(session.scalar(select(func.pg_try_advisory_xact_lock(
        func.hashtextextended("visionflow:render-narration:v1", 0),
    ))))


def narration_matches_render(work: dict, run: ProductionRun) -> bool:
    return bool(run.render_artifact and run.quality_report
                and work.get("revision") == run.review_revision
                and work.get("checksum") == run.render_artifact.checksum_sha256
                and work.get("report_id") == run.quality_report.report_id)


def try_acquire_render_completion_slot(session, job_id):
    """Serialize completion for one job without locking its row during QC."""
    return bool(session.scalar(select(func.pg_try_advisory_xact_lock(
        func.hashtextextended(f"visionflow:render-completion:{job_id}", 0),
    ))))


@contextmanager
def render_completion_slot(bind, job_id, *, keepalive_seconds: float = 20.0):
    """Hold a session-level advisory lock across QC without an open transaction.

    Advisory transaction locks force the request DB session to stay idle in
    transaction while R2 transfers and FFmpeg pixel QC run, which hits
    idle_in_transaction_session_timeout on Render Free. A committed session
    lock with periodic lightweight keepalives avoids both transaction and idle
    session timeouts while still serializing concurrent /complete calls.
    """
    from sqlalchemy.engine import Connection

    engine = bind.engine if isinstance(bind, Connection) else bind
    lock_key = f"visionflow:render-completion:{job_id}"
    params = {"key": lock_key}
    stop_event = threading.Event()
    conn_lock = threading.Lock()
    lock_conn = engine.connect()
    keepalive_thread = None
    acquired = False

    def _keepalive():
        while not stop_event.wait(keepalive_seconds):
            with conn_lock:
                if stop_event.is_set():
                    break
                try:
                    lock_conn.execute(text("SELECT 1"))
                    lock_conn.commit()
                except Exception:
                    break

    try:
        acquired = bool(lock_conn.scalar(text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))"), params))
        lock_conn.commit()
        if not acquired:
            yield False
            return
        if keepalive_seconds and keepalive_seconds > 0:
            keepalive_thread = threading.Thread(
                target=_keepalive,
                name=f"render-complete-keepalive-{job_id}",
                daemon=True,
            )
            keepalive_thread.start()
        yield True
    except BaseException:
        lock_conn.invalidate()
        raise
    finally:
        stop_event.set()
        if keepalive_thread is not None:
            keepalive_thread.join(timeout=5)
        try:
            if acquired:
                with conn_lock:
                    unlocked = lock_conn.scalar(text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))"), params)
                    if not unlocked:
                        lock_conn.invalidate()
                    else:
                        lock_conn.commit()
        except Exception:
            lock_conn.invalidate()
        finally:
            lock_conn.close()


def _completion_context(job, payload):
    data = dict(job.render_spec_json)
    if job.status == "COMPLETED":
        old = data.get("completion", {})
        if old.get("checksum_sha256") != payload.checksum_sha256 or old.get("storage_ref") != payload.storage_ref:
            raise ValueError("OUTPUT_COMPLETION_CONFLICT")
        return data, old
    upload = data.get("authorized_upload", {})
    if any(upload.get(key) != getattr(payload, key) for key in ("storage_ref", "checksum_sha256", "file_size_bytes")) or upload.get("attempt") != job.attempt:
        raise ValueError("OUTPUT_NOT_AUTHORIZED")
    return data, None


def complete_remote_render(session, job, lock_job, payload, storage):
    """Verify actual bytes without a row lock, then recheck the lease at commit."""
    from production.canonical_renderer import CanonicalFFmpegRenderer
    from production.quality_orchestrator import quality_orchestrator

    job_id = job.id
    data, replay = _completion_context(job, payload)
    if replay is not None:
        session.commit()
        return replay
    # Release any active transaction/connection on the request Session before slow
    # R2 transfers and FFmpeg QC so PostgreSQL idle timeouts never kill it.
    if hasattr(session, "rollback"):
        session.rollback()
    if hasattr(session, "close"):
        session.close()
    if not storage.object_exists(payload.storage_ref):
        raise ValueError("OUTPUT_NOT_FOUND")
    metadata = storage.metadata(payload.storage_ref)
    if int(metadata.get("ContentLength", 0)) != payload.file_size_bytes:
        raise ValueError("OUTPUT_SIZE_MISMATCH")
    if metadata.get("Metadata", {}).get("sha256") != payload.checksum_sha256:
        raise ValueError("OUTPUT_CHECKSUM_MISMATCH")
    manifest = PortableRenderManifest.model_validate(data["manifest"])
    with tempfile.TemporaryDirectory(prefix="visionflow-final-qc-") as temporary:
        path = Path(temporary) / "final.mp4"
        storage.download_to(payload.storage_ref, path)
        if path.stat().st_size != payload.file_size_bytes or sha256_file(path) != payload.checksum_sha256:
            raise ValueError("OUTPUT_CHECKSUM_MISMATCH")
        probe = CanonicalFFmpegRenderer().probe(path)
        spec = manifest.render_spec
        if (not probe.has_video or not probe.has_audio or probe.file_size_bytes <= 0
                or (probe.width, probe.height, probe.fps) != (spec.width, spec.height, spec.fps)
                or abs(probe.duration_seconds - spec.duration_seconds) > .5):
            raise ValueError("OUTPUT_INVALID")
        run = ProductionRun.model_validate(data["run_snapshot"])
        run.status = ProductionRunStatus.RENDERED
        artifact = RenderArtifact(
            run_id=run.id, output_path_ref=f"/api/v1/production/runs/{run.id}/video",
            storage_ref=payload.storage_ref, checksum_sha256=payload.checksum_sha256,
            internal_file_path=str(path), duration_seconds=probe.duration_seconds,
            width=probe.width, height=probe.height, fps=probe.fps, video_codec=probe.video_codec,
            audio_codec=probe.audio_codec, file_size_bytes=probe.file_size_bytes,
        )
        run.render_artifact = artifact
        run.output_video_url = artifact.output_path_ref
        from contextlib import nullcontext
        from production.tenant_scope import production_scope
        with production_scope(run.organization_id) if run.organization_id else nullcontext():
            quality_orchestrator.run_post_render_qc(
                run, artifact, allow_auto_render=False,
                defer_narration_review=True,
            )
        if run.status == ProductionRunStatus.READY:
            run.status = ProductionRunStatus.HUMAN_REVIEW_PENDING
        # Worker presigned PUTs remain valid until expiry. Promote verified bytes
        # to a backend-only key so late/stale PUTs cannot alter an accepted video.
        accepted_ref = f"visionflow/production/outputs/{job_id}/{payload.checksum_sha256}.mp4"
        storage.put_file(accepted_ref, path, "video/mp4")
        artifact.storage_ref = accepted_ref
        artifact.internal_file_path = None
    run.current_stage = "final_qc"
    run.progress_pct = 100
    from production.contracts import StageStatus
    for stage in run.stages:
        if stage.stage_name == 'render_handoff':
            from production.pipeline_stages import STAGE_VERSION
            from production.orchestrator import orchestrator
            stage.status = StageStatus.COMPLETED
            stage.execution_mode = 'REAL'
            stage.output_version = STAGE_VERSION
            stage.output_json = {'remote_job_id': str(job_id), 'state': 'HANDOFF_ACCEPTED',
                                 'accepted_artifact_sha256': payload.checksum_sha256}
            stage.output_hash = orchestrator.compute_input_hash(stage.output_json)
        if stage.stage_name == "final_qc":
            from production.pipeline_stages import STAGE_VERSION
            from production.orchestrator import orchestrator
            stage.status = StageStatus.COMPLETED
            stage.execution_mode = "REAL"
            stage.output_json = run.quality_report.model_dump(mode="json")
            stage.output_version = STAGE_VERSION
            stage.input_hash = orchestrator.compute_input_hash(orchestrator._stage_input(run, 'final_qc'))
            stage.output_hash = orchestrator.compute_input_hash(stage.output_json)
            stage.result_status = run.status
    run.updated_at = datetime.now(timezone.utc)
    job = lock_job()
    current, replay = _completion_context(job, payload)
    if replay is not None:
        session.commit()
        return replay
    if current != data:
        raise ValueError("OUTPUT_COMPLETION_CONFLICT")
    completion = {"job_id": str(job_id), "status": "COMPLETED", "run_status": run.status.value,
                  "storage_ref": payload.storage_ref, "checksum_sha256": payload.checksum_sha256,
                  "qc_report_id": run.quality_report.report_id}
    data["completion"] = completion
    data["run_snapshot"] = run.model_dump(mode="json")
    if os.getenv("VISIONFLOW_LOCAL_NARRATION_MODEL") and run.quality_report.details.get("render_observations"):
        data["narration_review_work"] = {
            "state": "pending", "revision": run.review_revision,
            "checksum": artifact.checksum_sha256, "report_id": run.quality_report.report_id,
        }
    job.render_spec_json = data
    job.output_artifact_ref = accepted_ref
    job.status = "COMPLETED"
    job.completed_at = datetime.now(timezone.utc)
    job.lease_expires_at = None
    from app.infrastructure.production_export_repository import record_verified_production_export
    from production.render_rights import evaluated_render_inputs

    inputs = None
    if data.get("visual_rights_receipts"):
        inputs = evaluated_render_inputs(run, manifest, data["visual_rights_receipts"])
    record_verified_production_export(session, run, job.id, input_rights=inputs)
    session.commit()
    # Compatibility cache is secondary; PostgreSQL is authoritative on restart.
    from production.repositories.run_repository import run_repository
    run_repository.update(run)
    return completion
