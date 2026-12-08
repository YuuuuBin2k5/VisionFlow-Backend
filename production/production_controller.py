"""
FastAPI Router for VisionFlow Auto Production System
Endpoints for launching autonomous video generation, checking stage progress, and retrieving plans.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from pathlib import Path
from datetime import datetime, timezone
import os
import uuid
import json
import subprocess
from fastapi import APIRouter, Header, HTTPException, Query, status, UploadFile, File
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from production.contracts import (
    AssetResolutionResult,
    AutoVideoRequest,
    ChannelProfileRecommendation,
    EditorPlan,
    ManualInterventionRecord,
    InterventionSource,
    ProductionRun,
    QualityReport,
    RightsState,
    RunEnvironment,
    ReviewSource,
    SceneAssetResolution,
    SceneFeedbackItem,
    SceneSearchFilter,
    SceneSearchResult,
    ScriptDiffGroundTruth,
    ScriptPlan,
    SourceAssetRecord,
    SourceInput,
    SourceKind,
    SourceSceneRecord,
    VisualPlan,
)
from production.config_loader import config_loader
from production.input_normalizer import InputNormalizer
from production.orchestrator import orchestrator
from production.pilot_learning import pilot_learning_service
from production.repositories.run_repository import run_repository
from production.tenant_scope import upload_root, actor, current_scope


router = APIRouter(prefix="/production", tags=["Auto Production"])
auto_production_router = APIRouter(prefix="/auto-production", tags=["Auto Production Spec v1"])


class CreateRunPayload(BaseModel):
    input_mode: str = "AUTO"
    instruction: Optional[str] = None
    raw_script: Optional[str] = None
    structured_payload: Optional[Dict[str, Any]] = None
    format: str = "auto"
    language: str = "vi"
    channel_profile_id: Optional[str] = None
    target_duration_sec: Optional[float] = None
    review_mode: str = "final_only"
    run_environment: str = "DEV"
    sources: Optional[List[Dict[str, Any]]] = None
    overrides: Optional[Dict[str, Any]] = None


class RetryStagePayload(BaseModel):
    stage_name: str


class InvalidatePayload(BaseModel):
    reason: str  # e.g. "visuals_changed", "voice_changed"


async def _handle_create_run(payload: CreateRunPayload, idempotency_key: str | None = None) -> ProductionRun:
    if {"editorial_schedule", "channel_profile_snapshot"}.intersection(payload.overrides or {}):
        raise HTTPException(422, "Schedule metadata is assigned by the Control Plane.")
    if not payload.instruction and not payload.sources and not payload.raw_script and not payload.structured_payload:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Either instruction, sources, raw_script, or structured_payload must be provided.",
        )
    try:
        normalized_request = InputNormalizer.normalize(
            raw_instruction=payload.instruction,
            raw_sources=payload.sources,
            requested_format=payload.format,
            language=payload.language,
            channel_profile_id=payload.channel_profile_id,
            target_duration_sec=payload.target_duration_sec,
            review_mode=payload.review_mode,
            overrides=payload.overrides,
            input_mode=payload.input_mode,
            raw_script=payload.raw_script,
            structured_payload=payload.structured_payload,
            run_environment=payload.run_environment,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid request input: {e}")

    from app.application.create_short_form import IdempotencyKeyConflict
    from app.application.production_intake import accept_production_run, durable_production_enabled
    if durable_production_enabled():
        from production.blocking import run_blocking
        try:
            return await run_blocking(accept_production_run, normalized_request, idempotency_key)
        except IdempotencyKeyConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    run = orchestrator.create_run(normalized_request)
    await orchestrator.start_run(run.id)
    return run


def _handle_get_run(run_id: str) -> ProductionRun:
    from app.application.production_intake import durable_production_enabled, get_production_snapshot, project_youtube_publication
    durable = get_production_snapshot(run_id) if durable_production_enabled() else None
    run = durable or run_repository.get(run_id)
    from production.remote_render import remote_render_enabled, load_remote_run
    if remote_render_enabled() or run is None:
        remote = load_remote_run(run_id, include_pending_narration=True)
        if remote:
            # Remote review decisions commit to this same PostgreSQL snapshot.
            # A local historical approval cannot override a newer render/edit.
            run = remote
    if not run:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Run {run_id} not found")
    from production.tenant_scope import owns
    if not owns(run.organization_id):
        raise HTTPException(status_code=404, detail="Run not found")
    return project_youtube_publication(run) if durable is not None else run


def _handle_get_pilot_run_summary(run_id: str) -> Dict[str, Any]:
    """Operator-facing, non-secret evidence for one real pilot run."""
    run = _handle_get_run(run_id)
    source_mix = {"user_source_clips": 0, "scene_library_clips": 0, "stock_clips": 0, "graphic_fallback_shots": 0, "static_images": 0}
    selected = []
    if run.resolved_assets:
        selected = [item.selected_candidate for item in run.resolved_assets.resolutions if item.selected_candidate]
    for item in selected:
        provider = item.provider.lower()
        if provider == "user_source": source_mix["user_source_clips"] += 1
        elif "scene_library" in provider: source_mix["scene_library_clips"] += 1
        elif "stock" in provider or "pexels" in provider: source_mix["stock_clips"] += 1
        elif provider == "graphic_fallback": source_mix["graphic_fallback_shots"] += 1
        if "image" in str(item.provenance.get("origin", "")).lower(): source_mix["static_images"] += 1
    total_shots = len(selected)
    source_mix["graphic_fallback_ratio"] = round(source_mix["graphic_fallback_shots"] / max(1, total_shots), 3)

    encoding: Dict[str, Any] = {}
    artifact = run.render_artifact
    media_path = Path(artifact.internal_file_path) if artifact and artifact.internal_file_path else None
    if media_path and media_path.is_file():
        try:
            result = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration,size,bit_rate:stream=codec_type,codec_name,profile,pix_fmt,width,height,r_frame_rate,bit_rate", "-of", "json", str(media_path)], capture_output=True, text=True, check=True)
            encoding = json.loads(result.stdout)
        except Exception as exc:
            encoding = {"probe_error": str(exc)}

    provider_execution = dict(run.provider_execution)
    provider_execution.setdefault("research", getattr(run.fact_pack, "research_mode", "NOT_RECORDED"))
    provider_execution.setdefault("story_script", "LOCAL" if run.script_plan else "NOT_RECORDED")
    provider_execution.setdefault("visual_planner", getattr(run.visual_plan, "planner_mode", "NOT_RECORDED"))
    provider_execution.setdefault("asset_retrieval", "NOT_RECORDED" if not selected else ",".join(sorted({item.provider for item in selected})))
    provider_execution.setdefault("tts", "NOT_RECORDED")
    provider_execution.setdefault("render", "LOCAL_DIRECT" if artifact else "NOT_RECORDED")
    provider_execution.setdefault("semantic_qc", "METADATA_ONLY" if run.quality_report else "NOT_RECORDED")
    return {
        "run_id": run.id, "run_environment": run.run_environment, "topic": run.request.instruction,
        "status": run.status, "duration_seconds": artifact.duration_seconds if artifact else None,
        "provider_execution": provider_execution, "full_live_e2e": run.full_live_e2e,
        "quality": run.quality_report.model_dump(mode="json") if run.quality_report else None,
        "cost": run.cost_telemetry.model_dump(mode="json") if run.cost_telemetry else None,
        "latency": run.latency_telemetry.model_dump(mode="json") if run.latency_telemetry else None,
        "auto_fixes": run.auto_fix_history, "human_review": run.human_review.model_dump(mode="json") if run.human_review else None,
        "real_operator_interventions": [item.model_dump(mode="json") for item in run.manual_interventions if item.intervention_source == InterventionSource.REAL_OPERATOR],
        "real_user_source_count": run.real_user_source_count, "fixture_source_count": run.fixture_source_count,
        "source_mix": source_mix, "encoding": encoding,
    }


def _handle_get_stages(run_id: str):
    run = _handle_get_run(run_id)
    return run.stages


def _handle_get_editor_plan(run_id: str) -> EditorPlan:
    run = _handle_review_run(run_id)
    if not run.editor_plan:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"EditorPlan not available for run {run_id}")
    return run.editor_plan


def _handle_get_quality_report(run_id: str) -> QualityReport:
    run = _handle_get_run(run_id)
    if not run.quality_report:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"QualityReport not available for run {run_id}")
    return run.quality_report


def _handle_get_visual_plan(run_id: str) -> VisualPlan:
    run = _handle_get_run(run_id)
    if not run.visual_plan:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"VisualPlan not available for run {run_id}")
    return run.visual_plan


def _handle_get_resolved_assets(run_id: str) -> AssetResolutionResult:
    run = _handle_get_run(run_id)
    if not run.resolved_assets:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Resolved assets not available for run {run_id}")
    from production.review_media import review_resolution
    return review_resolution(run.resolved_assets)


def _handle_review_run(run_id: str) -> ProductionRun:
    from production.review_media import review_resolution, review_candidate, http_media
    run = _handle_get_run(run_id).model_copy(deep=True)
    if run.resolved_assets:
        run.resolved_assets = review_resolution(run.resolved_assets)
    if run.editor_plan:
        for scene in run.editor_plan.scenes:
            for shot in scene.shots:
                shot.asset_file_path = None
                if shot.resolved_asset:
                    shot.resolved_asset = review_candidate(shot.resolved_asset)
                    shot.media_url = shot.resolved_asset.media_url
                    shot.thumbnail_url = shot.resolved_asset.preview_url
                else:
                    shot.media_url = http_media(shot.media_url)
                    shot.thumbnail_url = http_media(shot.thumbnail_url)
    return run


def _handle_playback(run_id: str):
    return _signed_render_playback(_handle_get_run(run_id))


def _signed_render_playback(run: ProductionRun):
    from datetime import datetime, timezone, timedelta
    from production.artifact_storage import get_artifact_storage
    from production.review_media import http_media
    artifact = run.render_artifact
    if not artifact or not artifact.storage_ref or artifact.duration_seconds <= 0:
        raise HTTPException(409, 'Chưa có bản render có thể phát')
    if run.status.value not in {'RENDERED', 'QC_RUNNING', 'HUMAN_REVIEW_PENDING', 'NEEDS_REVIEW', 'READY', 'APPROVED', 'CHANGES_REQUESTED', 'PUBLISHED'}:
        raise HTTPException(409, 'Bản render không còn hợp lệ với timeline hiện tại')
    try:
        storage = get_artifact_storage()
        metadata = storage.metadata(artifact.storage_ref)
        length = int(metadata.get('ContentLength', 0))
        if (length <= 0 or metadata.get('ContentType', '').split(';')[0] != 'video/mp4'
                or (artifact.file_size_bytes and length != artifact.file_size_bytes)
                or (artifact.checksum_sha256 and (metadata.get('Metadata') or {}).get('sha256') != artifact.checksum_sha256)):
            raise ValueError('INVALID_MP4_METADATA')
        url = http_media(storage.presigned_download(artifact.storage_ref))
        if not url:
            raise ValueError('INVALID_PLAYBACK_URL')
        return {'playback_url': url, 'expires_at': (datetime.now(timezone.utc) + timedelta(seconds=900)).isoformat(),
                'mime_type': 'video/mp4', 'duration_seconds': artifact.duration_seconds}
    except Exception:
        raise HTTPException(503, 'Không thể tải video từ kho media. Vui lòng thử lại.') from None


class SwapAssetPayload(BaseModel):
    scene_id: str
    shot_order: int = 1
    new_asset_id: str
    reason: Optional[str] = "Operator swapped asset"
    operator_id: Optional[str] = "operator"


def _handle_swap_asset(run_id: str, payload: SwapAssetPayload) -> SceneAssetResolution:
    from production.review_actions import swap
    try:
        return swap(run_id, payload.scene_id, payload.shot_order, payload.new_asset_id)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))


class ReviewShotPayload(BaseModel):
    scene_id: str
    shot_order: int = Field(ge=1)
    is_locked: bool = False


def _handle_visual_lock(run_id: str, payload: ReviewShotPayload):
    from production.review_actions import lock
    try:
        return lock(run_id, payload.scene_id, payload.shot_order, payload.is_locked)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


async def _handle_resolve_shot(run_id: str, payload: ReviewShotPayload):
    from production.review_actions import resolve_shot
    try:
        return await resolve_shot(run_id, payload.scene_id, payload.shot_order)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


async def _handle_retry_stage(run_id: str, payload: RetryStagePayload):
    run = _handle_get_run(run_id)
    stage_names = [s.stage_name for s in run.stages]
    if payload.stage_name not in stage_names:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Stage '{payload.stage_name}' does not exist in run stages: {stage_names}",
        )
    try:
        await orchestrator.retry_stage(run_id, payload.stage_name)
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    except OSError:
        raise HTTPException(503, 'Không thể lưu trạng thái retry. Vui lòng thử lại.') from None
    updated = run_repository.get(run_id)
    return updated


def _handle_invalidate(run_id: str, payload: InvalidatePayload):
    run = _handle_get_run(run_id)
    valid_reasons = {"visuals_changed", "voice_changed"}
    if payload.reason not in valid_reasons:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid reason '{payload.reason}'. Must be one of: {list(valid_reasons)}",
        )
    invalidated_stages = orchestrator.invalidate_for_change(run_id, payload.reason)
    updated = run_repository.get(run_id)
    return {
        "run_id": run_id,
        "reason": payload.reason,
        "invalidated_stages": invalidated_stages,
        "status": updated.status,
    }


class IngestSourcePayload(BaseModel):
    uri: Optional[str] = None
    file_ref: Optional[str] = None
    source_type: str = "video"
    rights_state: str = "UNKNOWN"


UPLOADS_DIR = Path(os.getenv("VISIONFLOW_UPLOADS_DIR", ".uploaded_sources")).resolve()


async def _handle_upload_source(file: UploadFile = File(...)) -> Dict[str, Any]:
    """Store a browser-selected source with bounded streaming and return a USER-provenance descriptor."""
    filename = Path(file.filename or "source").name
    suffix = Path(filename).suffix.lower()
    if suffix not in {".mp4", ".mov", ".webm", ".mp3", ".wav", ".m4a", ".jpg", ".jpeg", ".png"}:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Unsupported source file type")
    max_bytes = max(1024, int(os.getenv("VISIONFLOW_MAX_SOURCE_UPLOAD_BYTES", str(250 * 1024 * 1024))))
    uploads_dir = upload_root() if current_scope() else UPLOADS_DIR
    uploads_dir.mkdir(parents=True, exist_ok=True)
    source_id = f"src_{uuid.uuid4().hex[:12]}"
    target = uploads_dir / f"{source_id}{suffix}"
    total_bytes = 0
    too_large = False
    try:
        with open(target, "wb") as handle:
            while chunk := await file.read(1024 * 1024):
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    too_large = True
                    break
                handle.write(chunk)
    except Exception:
        target.unlink(missing_ok=True)
        raise
    if too_large:
        target.unlink(missing_ok=True)
        raise HTTPException(
            status_code=getattr(status, "HTTP_413_CONTENT_TOO_LARGE", 413),
            detail="Uploaded source exceeds maximum allowed size",
        )
    if total_bytes == 0:
        target.unlink(missing_ok=True)
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Uploaded source is empty")
    return {"source_id": source_id, "kind": "video", "file_ref": str(target), "rights_state": "UNKNOWN", "provenance": "USER", "filename": filename}


def _handle_delete_uploaded_source(source_id: str) -> Dict[str, Any]:
    """Delete a browser upload by its opaque server-issued identifier."""
    if not source_id.startswith("src_") or len(source_id) != 16 or not all(
        char in "0123456789abcdef" for char in source_id[4:]
    ):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid source identifier")

    from production.tenant_scope import current_scope
    uploads_root = upload_root() if current_scope() else UPLOADS_DIR.resolve()
    matches = [path for path in uploads_root.glob(f"{source_id}.*") if path.is_file()]
    if not matches:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Uploaded source not found")
    for path in matches:
        resolved = path.resolve()
        if resolved.parent != uploads_root:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid upload path")
        resolved.unlink()
    return {"source_id": source_id, "deleted": True}


class SearchScenesPayload(BaseModel):
    query: str
    filters: Optional[SceneSearchFilter] = None
    top_k: int = 5


def _sanitize_source_for_client(src: SourceAssetRecord) -> SourceAssetRecord:
    """Masks internal server filesystem paths before sending to client."""
    clone = src.model_copy()
    if clone.storage_ref and not clone.storage_ref.startswith("http"):
        clone.storage_ref = f"/api/v1/auto-production/sources/{clone.id}/media"
    return clone


def _sanitize_scene_for_client(scn: SourceSceneRecord) -> SourceSceneRecord:
    """Masks internal server filesystem paths in keyframes."""
    clone = scn.model_copy()
    clone.keyframes = [f"/api/v1/auto-production/scenes/{clone.id}/keyframes/{i}" for i in range(len(clone.keyframes))]
    return clone


async def _handle_ingest_source(payload: IngestSourcePayload) -> SourceAssetRecord:
    from production.contracts import SourceInput, SourceKind, RightsState
    from production.source_ingest import source_ingest_service, SecurityValidationError

    try:
        r_state = RightsState(payload.rights_state)
    except Exception:
        r_state = RightsState.UNKNOWN

    src_input = SourceInput(
        source_id=f"src_{uuid.uuid4().hex[:8]}",
        kind=SourceKind(payload.source_type) if payload.source_type in [e.value for e in SourceKind] else SourceKind.VIDEO,
        uri=payload.uri,
        file_ref=payload.file_ref,
        rights_state=r_state,
        provenance="USER",
    )

    try:
        record = source_ingest_service.ingest_source(src_input)
        return _sanitize_source_for_client(record)
    except SecurityValidationError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=f"Security rejection: {e}")
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


def _handle_get_source(source_id: str) -> SourceAssetRecord:
    from production.repositories.source_repository import get_source_repository
    repo = get_source_repository()
    src = repo.get(source_id)
    if not src:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Source {source_id} not found")
    return _sanitize_source_for_client(src)


def _handle_list_source_scenes(source_id: str) -> List[SourceSceneRecord]:
    from production.repositories.source_repository import get_scene_repository, get_source_repository
    src = get_source_repository().get(source_id)
    if not src:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Source {source_id} not found")
    scenes = get_scene_repository().list_by_source(source_id)
    return [_sanitize_scene_for_client(s) for s in scenes]


def _handle_get_scene(scene_id: str) -> SourceSceneRecord:
    from production.repositories.source_repository import get_scene_repository
    scn = get_scene_repository().get(scene_id)
    if not scn:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Scene {scene_id} not found")
    return _sanitize_scene_for_client(scn)


def _handle_search_scenes(payload: SearchScenesPayload) -> List[SceneSearchResult]:
    from production.embedding_service import embedding_service
    results = embedding_service.search_scenes(
        query=payload.query,
        filters=payload.filters,
        top_k=payload.top_k,
    )
    for r in results:
        if r.scene:
            r.scene = _sanitize_scene_for_client(r.scene)
    return results


def _handle_export_run(run_id: str) -> Dict[str, Any]:
    """
    Exports a clean, sanitized JSON representation of the current ScriptPlan / EditorPlan
    suitable for copy/pasting into developer JSON mode without leaking server secrets or internal paths.
    """
    run = _handle_get_run(run_id)
    export_data: Dict[str, Any] = {
        "export_version": "1.0",
        "input_mode": run.request.input_mode.value if hasattr(run.request, "input_mode") else "AUTO",
        "format": run.request.format.value if hasattr(run.request, "format") else "short",
        "language": run.request.language,
        "target_duration_sec": run.request.target_duration_sec,
    }
    if run.script_plan:
        export_data["script_plan"] = {
            "title": run.script_plan.title,
            "full_script": run.script_plan.full_script,
            "total_word_count": run.script_plan.total_word_count,
            "estimated_total_duration_sec": run.script_plan.estimated_total_duration_sec,
            "scenes": [
                {
                    "scene_index": s.scene_index,
                    "narration": s.narration,
                    "beat_ref": s.beat_ref,
                    "estimated_speech_duration_sec": s.estimated_speech_duration_sec,
                    "visual_cue": s.visual_cue,
                    "fact_refs": s.fact_refs,
                }
                for s in run.script_plan.scenes
            ],
        }
    if run.editor_plan:
        export_data["editor_plan"] = {
            "plan_id": run.editor_plan.plan_id,
            "script_version": run.editor_plan.script_version,
            "scenes": [
                {
                    "scene_id": scn.scene_id,
                    "narration": scn.narration,
                    "actual_duration_sec": scn.actual_duration_sec,
                    "shots": [
                        {
                            "shot_id": sh.shot_id,
                            "asset_id": sh.asset_id,
                            "duration_sec": sh.duration_sec,
                            "visual_role": sh.visual_role,
                            "match_score": sh.match_score,
                        }
                        for sh in scn.shots
                    ],
                }
                for scn in run.editor_plan.scenes
            ],
        }
    return export_data


class PartialRegenPayload(BaseModel):
    scene_id: Optional[str] = None
    voice_code: Optional[str] = None


class LockShotPayload(BaseModel):
    scene_id: str
    shot_id: str
    is_locked: bool = True


def _handle_get_timeline(run_id: str) -> Dict[str, Any]:
    from production.editor_planner import editor_planner
    run = _handle_get_run(run_id)
    if not run.editor_plan:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"EditorPlan not available for run {run_id}")
    project_name = run.script_plan.title if run.script_plan else "VisionFlow Master Project"
    return editor_planner.export_opencut_timeline(run.editor_plan, project_name=project_name)


async def _handle_regenerate_visual(run_id: str, payload: PartialRegenPayload):
    raise HTTPException(409, 'Dùng Tìm lại tại shot cần đổi trong Kiểm duyệt visual. Không tự thay toàn bộ timeline.')


async def _handle_regenerate_voice(run_id: str, payload: PartialRegenPayload):
    try:
        from production.review_actions import change_voice
        if not payload.voice_code:
            raise ValueError('Chọn voice trước khi tạo lại audio')
        updated_plan = await change_voice(run_id, payload.voice_code)
        return {"success": True, "message": "Voice audio regenerated and timeline reconciled successfully", "plan": updated_plan}
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception:
        raise HTTPException(503, 'Không thể tạo audio từ TTS provider. Bản cũ được giữ nguyên.') from None


async def _handle_voices(language: Optional[str] = Query(None)):
    from production.review_actions import voices
    try:
        return await voices(language=language)
    except Exception:
        raise HTTPException(503, 'Không thể tải danh sách giọng đọc') from None


def _handle_lock_shot(run_id: str, payload: LockShotPayload):
    try:
        from production.review_actions import lock
        run = _handle_get_run(run_id)
        scene = next((s for s in run.editor_plan.scenes if s.scene_id == payload.scene_id), None) if run.editor_plan else None
        order = next((shot.resolution_shot_order or i for i, shot in enumerate(scene.shots, 1) if shot.shot_id == payload.shot_id), None) if scene else None
        if not order:
            raise ValueError('Không tìm thấy shot')
        lock(run_id, payload.scene_id, order, payload.is_locked)
        return {"success": True, "message": "Shot lock status updated"}
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


def _handle_render_review(run_id: str):
    from production.review_actions import render_review
    try:
        return render_review(run_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    except Exception:
        raise HTTPException(503, 'Không thể gửi timeline tới worker. Vui lòng thử lại.') from None


def _handle_get_video(run_id: str):
    import os
    run = _handle_get_run(run_id)
    if not run.render_artifact:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Render artifact not available for run {run_id}")

    if run.render_artifact.storage_ref:
        from fastapi.responses import RedirectResponse
        return RedirectResponse(_signed_render_playback(run)['playback_url'], status_code=307)
    file_path = getattr(run.render_artifact, "internal_file_path", None)
    if not file_path or not os.path.exists(file_path):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rendered video file not found on disk")

    return FileResponse(file_path, media_type="video/mp4", filename=f"{run_id}_final.mp4")


def _handle_trigger_auto_fix(run_id: str):
    from production.quality_orchestrator import quality_orchestrator
    run = _handle_get_run(run_id)
    if not run.render_artifact:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot auto-fix before video is rendered")

    report = quality_orchestrator.run_post_render_qc(run, run.render_artifact)
    run_repository.update(run)
    return {"success": True, "status": run.status, "quality_report": report}


def _handle_list_runs(limit: int = 20) -> List[ProductionRun]:
    from app.application.production_intake import durable_production_enabled, list_production_snapshots
    limit = max(1, min(int(limit), 100))
    legacy = run_repository.list_all(limit=limit)
    if not durable_production_enabled():
        return legacy
    durable = list_production_snapshots(limit)
    candidates = {run.id: run for run in [*legacy, *durable]}
    return sorted(candidates.values(), key=lambda run: run.created_at, reverse=True)[:limit]


async def _create_run_api(
    payload: CreateRunPayload, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> ProductionRun:
    return await _handle_create_run(payload, idempotency_key)


# Register routes on both routers (/production and /auto-production)
for r in [router, auto_production_router]:
    r.add_api_route('/voices', _handle_voices, methods=['GET'])
    r.add_api_route("/runs", _create_run_api, methods=["POST"], response_model=ProductionRun, status_code=status.HTTP_201_CREATED)
    r.add_api_route("/runs", _handle_list_runs, methods=["GET"], response_model=List[ProductionRun])
    r.add_api_route("/runs/{run_id}", _handle_review_run, methods=["GET"], response_model=ProductionRun)
    r.add_api_route("/runs/{run_id}/playback", _handle_playback, methods=["GET"])
    r.add_api_route("/runs/{run_id}/render", _handle_render_review, methods=["POST"])
    r.add_api_route("/runs/{run_id}/assets/lock", _handle_visual_lock, methods=["POST"])
    r.add_api_route("/runs/{run_id}/assets/resolve", _handle_resolve_shot, methods=["POST"])
    r.add_api_route("/runs/{run_id}/stages", _handle_get_stages, methods=["GET"])
    r.add_api_route("/runs/{run_id}/export", _handle_export_run, methods=["GET"])
    r.add_api_route("/runs/{run_id}/editor-plan", _handle_get_editor_plan, methods=["GET"], response_model=EditorPlan)
    r.add_api_route("/runs/{run_id}/timeline", _handle_get_timeline, methods=["GET"])
    r.add_api_route("/runs/{run_id}/video", _handle_get_video, methods=["GET"])
    r.add_api_route("/runs/{run_id}/auto-fix", _handle_trigger_auto_fix, methods=["POST"])
    r.add_api_route("/runs/{run_id}/regenerate/visual", _handle_regenerate_visual, methods=["POST"])
    r.add_api_route("/runs/{run_id}/regenerate/voice", _handle_regenerate_voice, methods=["POST"])
    r.add_api_route("/runs/{run_id}/shots/lock", _handle_lock_shot, methods=["POST"])
    r.add_api_route("/runs/{run_id}/quality-report", _handle_get_quality_report, methods=["GET"], response_model=QualityReport)
    r.add_api_route("/runs/{run_id}/visual-plan", _handle_get_visual_plan, methods=["GET"], response_model=VisualPlan)
    r.add_api_route("/runs/{run_id}/resolved-assets", _handle_get_resolved_assets, methods=["GET"], response_model=AssetResolutionResult)
    r.add_api_route("/runs/{run_id}/assets/swap", _handle_swap_asset, methods=["POST"], response_model=SceneAssetResolution)
    r.add_api_route("/runs/{run_id}/retry", _handle_retry_stage, methods=["POST"], response_model=ProductionRun)
    r.add_api_route("/runs/{run_id}/invalidate", _handle_invalidate, methods=["POST"])

    # Phase 2 Source Intelligence & Scene Library API
    r.add_api_route("/sources/ingest", _handle_ingest_source, methods=["POST"], response_model=SourceAssetRecord, status_code=status.HTTP_201_CREATED)
    r.add_api_route("/sources/{source_id}", _handle_get_source, methods=["GET"], response_model=SourceAssetRecord)
    r.add_api_route("/sources/{source_id}/scenes", _handle_list_source_scenes, methods=["GET"], response_model=List[SourceSceneRecord])
    r.add_api_route("/scenes/{scene_id}", _handle_get_scene, methods=["GET"], response_model=SourceSceneRecord)
    r.add_api_route("/scenes/search", _handle_search_scenes, methods=["POST"], response_model=List[SceneSearchResult])


@router.post("/runs/{run_id}/cancel")
@auto_production_router.post("/runs/{run_id}/cancel")
async def cancel_production_run(run_id: str):
    """Cancel an active production run."""
    _handle_get_run(run_id)  # Includes durable remote runs after cache loss.
    try:
        cancelled = await orchestrator.cancel_run(run_id)
    except PermissionError:
        raise HTTPException(404, 'Run not found') from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    if not cancelled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Run {run_id} not found")
    return {"success": True, "message": f"Run {run_id} cancelled"}


class ResumeSubmissionPayload(BaseModel):
    expected_revision: int = Field(ge=0)


@router.post('/runs/{run_id}/resume')
@auto_production_router.post('/runs/{run_id}/resume')
async def resume_production_run(run_id: str, payload: ResumeSubmissionPayload):
    import asyncio
    await asyncio.to_thread(_handle_get_run, run_id)
    try:
        return await orchestrator.request_resume(run_id, payload.expected_revision)
    except ValueError as exc:
        code = str(exc).split(':', 1)[0]
        messages = {
            'STALE_RUN_REVISION': 'Trạng thái đã thay đổi. Hãy tải lại phiên trước khi tiếp tục.',
            'RUN_EXECUTION_BUSY': 'Phiên xử lý vẫn đang chạy. Hãy chờ kết quả hiện tại.',
            'EXECUTION_OUTCOME_UNRESOLVED': 'Chưa xác định kết quả của lần xử lý trước. Hãy đối soát trước khi chạy lại để tránh phát sinh phí trùng.',
            'EXECUTION_SCOPE_MISSING': 'Phiên cũ chưa lưu phạm vi xử lý. Hãy chọn render hoặc thử lại bước cần thiết.',
            'EXECUTION_SCOPE_CHANGED': 'Nội dung hoặc phạm vi đã thay đổi. Hãy tải lại và chọn thao tác cho phiên hiện tại.',
            'EXECUTION_SCOPE_INVALID': 'Phạm vi xử lý đã lưu không hợp lệ. Hãy chọn lại thao tác cần thực hiện.',
            'EXECUTION_CHECKPOINT_MISSING': 'Thiếu dữ liệu của bước đã lưu. Hãy kiểm tra và thử lại bước cần thiết.',
            'CHECKPOINT_FAILED_USE_RETRY': 'Một bước đã thất bại. Hãy xử lý lỗi rồi chọn thử lại bước đó.',
        }
        raise HTTPException(409, messages.get(code, 'Chưa thể tiếp tục phiên này. Hãy tải lại và kiểm tra lỗi.'),
            headers={'X-VisionFlow-Error-Code': code if code in messages else 'RESUME_CONFLICT'}) from None


@router.get("/config")
@auto_production_router.get("/config")
async def get_production_config():
    """Retrieve runtime defaults and thresholds for the UI."""
    return {
        "production_defaults": config_loader.production_defaults,
        "quality_thresholds": config_loader.quality_thresholds,
    }


# Handler implementations for Phase 7
from production.contracts import HumanReviewRatings, HumanReviewRecord
from production.human_review import human_review_service, HumanReviewError
from production.editorial_assessment import EditorialAssessmentRequest, record_editorial_assessment
from app.application.technical_recheck import TechnicalRecheckRequest
from production.publishing_bridge import publishing_bridge, PublicationRequest, PublishingSafetyError
from production.storage_lifecycle import storage_lifecycle
from production.render_queue import render_queue
from worker.config.render_profile import resolve_ffmpeg_exe, resolve_ffprobe_exe


class ReviewSubmissionPayload(BaseModel):
    expected_revision: Optional[int] = Field(default=None, ge=0)
    expected_artifact_sha256: Optional[str] = None
    reviewer: str
    ratings: Optional[HumanReviewRatings] = None
    decision: str = "APPROVED"  # APPROVED or CHANGES_REQUESTED
    notes: Optional[str] = None
    changed_scenes: List[int] = Field(default_factory=list)
    scene_feedback: Optional[Dict[int, SceneFeedbackItem]] = None


class PublishSubmissionPayload(BaseModel):
    platform: str = "youtube"
    channel_id: str = "default_channel"
    title: Optional[str] = None
    description: Optional[str] = None
    override_auto_publish: bool = False
    publisher_connection_id: uuid.UUID | None = None
    expected_revision: Optional[int] = Field(default=None, ge=0)
    expected_artifact_sha256: Optional[str] = None


class InterventionPayload(BaseModel):
    intervention_type: str
    scene_index: Optional[int] = None
    description: str = ""
    before_value: Optional[Any] = None
    after_value: Optional[Any] = None
    operator_id: str = "operator"


class ScriptEditPayload(BaseModel):
    script_plan: Dict[str, Any]
    operator_id: str = "operator"
    categories: Optional[List[str]] = None


def _handle_submit_review(run_id: str, payload: ReviewSubmissionPayload) -> HumanReviewRecord:
    if payload.decision == "APPROVED" and (payload.expected_revision is None or not payload.expected_artifact_sha256):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Current revision and artifact checksum are required for approval; refresh the run")
    try:
        return human_review_service.submit_review(
            run_id=run_id,
            reviewer=actor(payload.reviewer),
            ratings=payload.ratings,
            decision=payload.decision,
            notes=payload.notes,
            changed_scenes=payload.changed_scenes,
            scene_feedback=payload.scene_feedback,
            review_source=ReviewSource.REAL_OPERATOR,
            client_source="production_ui",
            expected_revision=payload.expected_revision,
            expected_artifact_sha256=payload.expected_artifact_sha256,
        )
    except HumanReviewError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


def _handle_get_review(run_id: str) -> HumanReviewRecord:
    rec = human_review_service.get_review(run_id)
    if not rec:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No review found for run {run_id}")
    return rec


def _handle_editorial_assessment(run_id: str, payload: EditorialAssessmentRequest):
    from app.application.production_intake import durable_production_enabled, get_production_snapshot
    from production.remote_render import remote_render_enabled
    from production.review_actions import edit_run

    if not durable_production_enabled() or not remote_render_enabled() or get_production_snapshot(run_id) is None:
        raise HTTPException(409, "Editorial assessment requires a durable remote render.")
    try:
        with edit_run(run_id, require_remote=True, evaluate_delegation=True) as run:
            record_editorial_assessment(run, payload, actor())
    except (ValueError, PermissionError) as exc:
        raise HTTPException(409, str(exc)) from exc
    return _handle_review_run(run_id)


def _handle_get_review_dataset() -> List[Dict[str, Any]]:
    return human_review_service.export_dataset()


async def _handle_technical_recheck(run_id: str, payload: TechnicalRecheckRequest):
    from app.application.technical_recheck import recheck_remote_technical_quality
    from production.blocking import run_blocking
    from production.remote_render import remote_render_enabled

    if not remote_render_enabled():
        raise HTTPException(409, "REMOTE_EXPORT_REQUIRED")
    try:
        await run_blocking(recheck_remote_technical_quality, run_id, payload)
    except (ValueError, PermissionError) as exc:
        raise HTTPException(409, str(exc)) from None
    except OSError:
        raise HTTPException(503, "Không tải được bản render để kiểm tra lại.") from None
    return _handle_get_run(run_id)


def _handle_record_intervention(run_id: str, payload: InterventionPayload) -> ManualInterventionRecord:
    try:
        return pilot_learning_service.record_manual_intervention(
            run_id=run_id,
            intervention_type=payload.intervention_type,
            scene_index=payload.scene_index,
            description=payload.description,
            before_value=payload.before_value,
            after_value=payload.after_value,
            operator_id=actor(payload.operator_id),
            intervention_source=InterventionSource.REAL_OPERATOR,
        )
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


def _handle_script_edit(run_id: str, payload: ScriptEditPayload) -> ScriptDiffGroundTruth:
    try:
        script_plan = ScriptPlan.model_validate(payload.script_plan)
        return pilot_learning_service.record_script_edit(
            run_id=run_id,
            edited_script_plan=script_plan,
            operator_id=actor(payload.operator_id),
            categories=payload.categories,
        )
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


def _handle_get_pilot_report(channel_id: Optional[str] = None) -> Dict[str, Any]:
    return pilot_learning_service.compile_pilot_report(channel_id=channel_id)


def _handle_get_recommendations(channel_id: str) -> List[ChannelProfileRecommendation]:
    return pilot_learning_service.generate_channel_recommendations(channel_id)


def _handle_approve_recommendation(channel_id: str, rec_id: str) -> Dict[str, Any]:
    try:
        ok = pilot_learning_service.apply_recommendation(channel_id, rec_id, operator_id=actor())
        return {"success": ok, "recommendation_id": rec_id, "status": "APPROVED"}
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


def _handle_reject_recommendation(channel_id: str, rec_id: str) -> Dict[str, Any]:
    try:
        ok = pilot_learning_service.reject_recommendation(rec_id, operator_id=actor())
        return {"success": ok, "recommendation_id": rec_id, "status": "REJECTED"}
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


def _handle_list_pilot_runs(limit: int = 50) -> List[ProductionRun]:
    runs = run_repository.list_all(limit=limit)
    return [r for r in runs if r.run_environment == RunEnvironment.PILOT]


def _handle_publish_run(run_id: str, payload: PublishSubmissionPayload):
    run = _handle_get_run(run_id)
    from app.application.production_intake import durable_production_enabled, get_production_snapshot
    if durable_production_enabled() and get_production_snapshot(run_id) is not None:
        from app.application.advance_workflow import WorkflowStateConflict
        from app.application.production_publication import request_production_publication
        if (payload.platform.lower() != "youtube" or payload.override_auto_publish
                or not payload.publisher_connection_id or payload.title is not None or payload.description is not None):
            raise HTTPException(422, "Select a YouTube connection and use the approved publication metadata")
        try:
            result = request_production_publication(
                run_id,
                payload.publisher_connection_id,
                expected_revision=payload.expected_revision,
                expected_artifact_sha256=payload.expected_artifact_sha256,
            )
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (WorkflowStateConflict, ValueError) as exc:
            raise HTTPException(409, str(exc)) from exc
        if result is None:
            raise HTTPException(404, "Production workflow not found")
        return result
    title = payload.title or (run.script_plan.title if run.script_plan else "VisionFlow Short")
    desc = payload.description or (run.script_plan.full_script[:200] if run.script_plan else "")
    req = PublicationRequest(
        run_id=run_id,
        platform=payload.platform,
        channel_id=payload.channel_id,
        title=title,
        description=desc,
        override_auto_publish=payload.override_auto_publish,
        expected_revision=payload.expected_revision,
        expected_artifact_sha256=payload.expected_artifact_sha256,
    )
    try:
        return publishing_bridge.request_publication(req, run=run)
    except PublishingSafetyError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


def _handle_health_check() -> Dict[str, Any]:
    def inspect_tool(resolver):
        try:
            result = subprocess.run([resolver(), '-version'], capture_output=True, text=True, timeout=4)
            if result.returncode == 0 and result.stdout.strip():
                return {'available': True, 'check_status': 'PASS', 'version': result.stdout.splitlines()[0]}
            return {'available': False, 'check_status': 'FAIL'}
        except Exception:
            return {'available': False, 'check_status': 'FAIL'}
    ffmpeg = inspect_tool(resolve_ffmpeg_exe)
    ffprobe = inspect_tool(resolve_ffprobe_exe)
    return {
        "status": "NOT_EVALUATED" if ffmpeg['available'] and ffprobe['available'] else "DEGRADED",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "components": {
            "ffmpeg": ffmpeg,
            "ffprobe": ffprobe,
            "database": {"connected": None, "check_status": "NOT_EVALUATED"},
            "storage": {"check_status": "NOT_EVALUATED"},
            "render_queue": {"check_status": "NOT_EVALUATED"},
        },
    }


def _handle_observability_metrics() -> Dict[str, Any]:
    runs = run_repository.list_all(limit=200)
    total_runs = len(runs)
    status_counts: Dict[str, int] = {}
    for r in runs:
        st = r.status.value if hasattr(r.status, "value") else str(r.status)
        status_counts[st] = status_counts.get(st, 0) + 1

    ready_count = status_counts.get("READY", 0) + status_counts.get("APPROVED", 0)
    ready_rate = round(ready_count / total_runs * 100.0, 1) if total_runs else None
    active_jobs = render_queue.list_active_jobs()
    if current_scope():
        active_jobs = [job for job in active_jobs if run_repository.get(job.run_id)]

    return {
        "total_runs_recorded": total_runs,
        "ready_rate_pct": ready_rate,
        "status_distribution": status_counts,
        "active_queue_jobs": len(active_jobs),
        "storage": {"check_status": "NOT_EVALUATED", "scope": "organization"} if current_scope() else storage_lifecycle.get_storage_stats(),
    }


def _handle_get_thumbnail(run_id: str, filename: str) -> FileResponse:
    _handle_get_run(run_id)
    from production.thumbnail_generator import THUMBNAIL_LOCAL_DIR
    import re
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', filename) or filename in {'.', '..'}:
        raise HTTPException(status_code=404, detail='Thumbnail not found')
    root = (THUMBNAIL_LOCAL_DIR / run_id).resolve()
    thumb_path = (root / filename).resolve()
    if thumb_path.parent != root or not thumb_path.is_file():
        raise HTTPException(status_code=404, detail="Thumbnail not found")
    media_type = "image/svg+xml" if filename.endswith(".svg") else "image/jpeg"
    return FileResponse(path=str(thumb_path), media_type=media_type)


# Register Phase 7 Human Review, Publishing, Health & Observability + Pilot Learning API
for r in [router, auto_production_router]:
    r.add_api_route("/sources/upload", _handle_upload_source, methods=["POST"])
    r.add_api_route("/sources/upload/{source_id}", _handle_delete_uploaded_source, methods=["DELETE"])
    r.add_api_route("/runs/{run_id}/pilot-summary", _handle_get_pilot_run_summary, methods=["GET"])
    r.add_api_route("/runs/{run_id}/review", _handle_submit_review, methods=["POST"], response_model=HumanReviewRecord)
    r.add_api_route("/runs/{run_id}/review", _handle_get_review, methods=["GET"], response_model=HumanReviewRecord)
    r.add_api_route("/runs/{run_id}/editorial-assessment", _handle_editorial_assessment, methods=["POST"], response_model=ProductionRun)
    r.add_api_route("/runs/{run_id}/technical-recheck", _handle_technical_recheck, methods=["POST"], response_model=ProductionRun)
    r.add_api_route("/reviews/dataset", _handle_get_review_dataset, methods=["GET"])
    r.add_api_route("/runs/{run_id}/interventions", _handle_record_intervention, methods=["POST"], response_model=ManualInterventionRecord)
    r.add_api_route("/runs/{run_id}/script-edit", _handle_script_edit, methods=["POST"], response_model=ScriptDiffGroundTruth)
    r.add_api_route("/pilot/report", _handle_get_pilot_report, methods=["GET"])
    r.add_api_route("/pilot/runs", _handle_list_pilot_runs, methods=["GET"], response_model=List[ProductionRun])
    r.add_api_route("/channels/{channel_id}/recommendations", _handle_get_recommendations, methods=["GET"], response_model=List[ChannelProfileRecommendation])
    r.add_api_route("/channels/{channel_id}/recommendations/{rec_id}/approve", _handle_approve_recommendation, methods=["POST"])
    r.add_api_route("/channels/{channel_id}/recommendations/{rec_id}/reject", _handle_reject_recommendation, methods=["POST"])
    r.add_api_route("/runs/{run_id}/publish", _handle_publish_run, methods=["POST"])
    r.add_api_route("/health", _handle_health_check, methods=["GET"])
    r.add_api_route("/observability", _handle_observability_metrics, methods=["GET"])
    r.add_api_route("/runs/{run_id}/thumbnails/{filename}", _handle_get_thumbnail, methods=["GET"])


