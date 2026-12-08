"""
Production Orchestrator for VisionFlow Auto Production System (v1)
State machine, stage dependency graph, idempotency caching, stage-level retry,
and dependency invalidation rules. Honest STUB vs REAL execution tracking.
"""

from __future__ import annotations

import asyncio
import threading
import hashlib
import json
import logging
import time
import uuid

logger = logging.getLogger("visionflow.production.orchestrator")
from typing import Any, Dict, List, Optional, Set
from production.contracts import (
    AutoVideoRequest,
    EditorPlan,
    EditorialLearningRecord,
    InputMode,
    ManualInterventionRecord,
    ManualInterventionType,
    ProductionRun,
    ProductionRunStatus,
    ProductionStageRun,
    QualityReport,
    QualityStatus,
    RunEnvironment,
    ScenePlan,
    ScriptPlan,
    ShotPlan,
    StageStatus,
)
from production.config_loader import config_loader
from production.input_normalizer import ScriptParser, JSONNormalizer
from production.repositories.run_repository import run_repository
from production.source_ingest import source_ingest_service
from production.scene_indexer import scene_indexer
from production.source_analyzer import source_analyzer
from production.embedding_service import embedding_service
from production.research_service import research_agent
from production.story_planner import story_planner
from production.script_service import script_engine
from production.script_quality_gate import script_quality_gate
from production.visual_planner import visual_planner
from production.asset_resolver import asset_resolver
from production.editor_planner import editor_planner
from production.tts_service import tts_service, SceneTTSResult
from production.render_handoff import render_handoff
from production.quality_orchestrator import quality_orchestrator



# 15 stages with Source Intelligence Foundation in Phase 2
ORDERED_STAGES = [
    "input_normalization",
    "source_ingest",
    "scene_indexing",
    "scene_analysis",
    "scene_embedding",
    "scene_retrieval",
    "research_story",
    "script_generation",
    "script_quality_gate",
    "visual_planning",
    "asset_resolution",
    "editor_planning",
    "tts_timing",
    "timeline_compose",
    "render_handoff",
    "final_qc",
]

# Phase 6 Reality Map: Video Render & Final QC are REAL!
STAGE_REALITY_MAP = {
    "input_normalization": "REAL",
    "source_ingest": "REAL",
    "scene_indexing": "REAL",
    "scene_analysis": "REAL",
    "scene_embedding": "REAL",
    "scene_retrieval": "REAL",
    "research_story": "REAL",
    "script_generation": "REAL",
    "script_quality_gate": "REAL",
    "visual_planning": "REAL",
    "asset_resolution": "REAL",
    "editor_planning": "REAL",
    "tts_timing": "REAL",
    "timeline_compose": "REAL",
    "render_handoff": "REAL",
    "final_qc": "REAL",
}

STAGE_PROGRESS_MAP = {
    "input_normalization": 5,
    "source_ingest": 15,
    "scene_indexing": 25,
    "scene_analysis": 35,
    "scene_embedding": 45,
    "scene_retrieval": 50,
    "research_story": 55,
    "script_generation": 60,
    "script_quality_gate": 65,
    "visual_planning": 70,
    "asset_resolution": 75,
    "editor_planning": 80,
    "tts_timing": 88,
    "timeline_compose": 94,
    "render_handoff": 97,
    "final_qc": 100,
}




# The actual data dependencies, not just positions in the UI progress list.
STAGE_DEPENDENCIES = {
    "input_normalization": set(), "source_ingest": {"input_normalization"},
    "scene_indexing": {"source_ingest"}, "scene_analysis": {"scene_indexing"},
    "scene_embedding": {"scene_analysis"}, "scene_retrieval": {"scene_embedding"},
    "research_story": {"scene_analysis"}, "script_generation": {"research_story"},
    "script_quality_gate": {"script_generation"},
    "visual_planning": {"script_generation", "script_quality_gate"},
    "asset_resolution": {"visual_planning"},
    "editor_planning": {"asset_resolution", "script_generation"},
    "tts_timing": {"script_generation", "script_quality_gate"},
    "timeline_compose": {"editor_planning", "tts_timing"},
    "render_handoff": {"timeline_compose"}, "final_qc": {"render_handoff"},
}

class ProductionOrchestrator:
    _instance: Optional[ProductionOrchestrator] = None
    _execution_locks: Dict[str, threading.Lock] = {}
    _active_tasks: Dict[str, asyncio.Task] = {}
    _stage_execution_counts: Dict[str, int] = {}   # key: f"{run_id}:{stage_name}" -> run count

    def __new__(cls) -> ProductionOrchestrator:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    @staticmethod
    def _retention_policy_enabled(run: ProductionRun) -> bool:
        """Keep legacy channels stable while enforcing the YuuBin editorial policy."""
        profile = (run.request.channel_profile_id or run.channel_profile_id or "").strip().lower()
        override = (run.request.overrides or {}).get("editorial_profile")
        return profile in {"goc_chiem_nghiem_yuubin", "góc_chiêm_nghiệm_yuubin"} or override == "yuubin_evidence_first"

    @staticmethod
    def _voice_rate_for_run(run: ProductionRun) -> float:
        profile = (run.request.channel_profile_id or run.channel_profile_id or "").strip().lower()
        if profile == "goc_chiem_nghiem_yuubin":
            return 1.12
        return 1.0

    @staticmethod
    def _learning_record_from_gate(run: ProductionRun) -> Optional[EditorialLearningRecord]:
        report = run.script_gate_report.retention_lint if run.script_gate_report else None
        if not report:
            return None
        return EditorialLearningRecord(
            content_bucket=(run.request.overrides or {}).get("content_bucket"),
            topic_type=(run.request.overrides or {}).get("topic_type"),
            physical_evidence_type=(run.request.overrides or {}).get("physical_evidence_type"),
            hook_type="evidence" if report.hook_strength >= 6 else "question_or_contradiction",
            second_hook_type="information_gain" if report.second_hook_strength >= 4 else "weak",
            first_frame_type=(run.request.overrides or {}).get("first_frame_type"),
            reveal_count=report.information_gain_count,
            correction_present=report.correction_present,
            human_payoff=report.human_payoff_present,
            estimated_duration=run.script_plan.estimated_total_duration_sec if run.script_plan else 0.0,
            experiment_variable=(run.request.overrides or {}).get("experiment_variable"),
            background_tax_level=report.background_tax,
            first_10s_viability=report.first_10s_viability,
            information_gain_count=report.information_gain_count,
            hook_1_type=report.hook_1_type,
            hook_2_type=report.hook_2_type,
            background_entry_second=report.estimated_background_entry_second,
            first_evidence_second=report.estimated_first_evidence_second,
            second_information_gain_second=report.estimated_second_information_gain_second,
            largest_information_gap_seconds=report.max_information_gap_sec,
        )

    @staticmethod
    def compute_input_hash(data: Any) -> str:
        serialized = json.dumps(data, sort_keys=True, default=str)
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()

    def get_execution_count(self, run_id: str, stage_name: str) -> int:
        return self._stage_execution_counts.get(f"{run_id}:{stage_name}", 0)

    def create_run(self, request: AutoVideoRequest) -> ProductionRun:
        run = self.build_run(request, f"run_{uuid.uuid4().hex[:12]}")
        return run_repository.create(run)

    def build_run(self, request: AutoVideoRequest, run_id: str) -> ProductionRun:
        """Build the initial snapshot so the caller can choose its transaction boundary."""
        from production.execution_intent import bind_execution_intent
        from production.tenant_scope import current_scope

        scope = current_scope()
        
        stages = [
            ProductionStageRun(
                id=f"stg_{uuid.uuid4().hex[:8]}",
                run_id=run_id,
                stage_name=stage_name,
                status=StageStatus.PENDING,
                execution_mode="NOT_RUN",
                is_cached=False,
            )
            for stage_name in ORDERED_STAGES
        ]

        run = ProductionRun(
            id=run_id,
            organization_id=scope.organization_id if scope else None,
            channel_profile_id=request.channel_profile_id,
            run_environment=getattr(request, "run_environment", RunEnvironment.DEV),
            status=ProductionRunStatus.CREATED,
            mode="auto",
            request=request,
            current_stage=ORDERED_STAGES[0],
            progress_pct=0,
            stages=stages,
        )
        bind_execution_intent(run)
        return run

    def get_run(self, run_id: str) -> Optional[ProductionRun]:
        return run_repository.get(run_id)

    async def start_run(self, run_id: str, *, resume=False, expected_revision=None) -> None:
        """Starts asynchronous pipeline execution."""
        from production.tenant_scope import current_scope, production_scope
        run = run_repository.get(run_id)
        if not run:
            raise ValueError("Run not found in this organization")
        existing = self._active_tasks.get(run_id)
        if existing and not existing.done():
            raise ValueError('RUN_EXECUTION_BUSY')
        if run.organization_id:
            subject = current_scope().subject if current_scope() else None
            with production_scope(run.organization_id, subject):
                task = asyncio.create_task(self.resume_run(run_id, expected_revision=expected_revision) if resume else self._execute_pipeline(run_id))
        else:
            task = asyncio.create_task(self.resume_run(run_id, expected_revision=expected_revision) if resume else self._execute_pipeline(run_id))
        self._active_tasks[run_id] = task
        def finished(completed):
            if self._active_tasks.get(run_id) is completed:
                self._active_tasks.pop(run_id, None)
            if not completed.cancelled() and completed.exception() is not None:
                logger.warning('Background execution stopped for %s (%s)', run_id, type(completed.exception()).__name__)
        task.add_done_callback(finished)

    async def request_resume(self, run_id: str, expected_revision: int):
        from production.remote_render import remote_render_enabled, load_remote_run
        if remote_render_enabled():
            remote = await asyncio.to_thread(load_remote_run, run_id)
            if remote:
                if remote.review_revision != expected_revision:
                    raise ValueError('STALE_RUN_REVISION: Refresh before resuming')
                return {'accepted': False, 'message': 'Đã khôi phục trạng thái render hiện tại; không gửi thêm job tới worker.'}
        run = run_repository.get(run_id)
        if not run or run.review_revision != expected_revision:
            raise ValueError('STALE_RUN_REVISION: Refresh before resuming')
        task = self._active_tasks.get(run_id)
        lock = self._execution_locks.get(run_id)
        if (task and not task.done()) or (lock and lock.locked()):
            raise ValueError('RUN_EXECUTION_BUSY: Phiên xử lý đang chạy')
        from production.execution_intent import validate_resume
        validate_resume(run)
        await self.start_run(run_id, resume=True, expected_revision=expected_revision)
        return {'accepted': True, 'message': 'Đã nhận yêu cầu tiếp tục đúng phạm vi đã lưu. Kết quả đang chờ xử lý.'}

    async def cancel_run(self, run_id: str) -> bool:
        from production.contracts import PublicationStatus
        from production.remote_render import remote_render_enabled, cancel_remote_render
        remote = None
        if remote_render_enabled():
            remote = await asyncio.to_thread(cancel_remote_render, run_id)
        task = self._active_tasks.get(run_id)
        if task and not task.done():
            task.cancel()
        if remote is not None:
            return True  # The authoritative cancellation already committed.
        run = run_repository.get(run_id)
        if not run:
            return False
        run = run.model_copy(deep=True)
        if run.status != ProductionRunStatus.CANCELLED:
            run.review_revision += 1
        run.status = ProductionRunStatus.CANCELLED
        run.human_review = None
        run.publication_status = PublicationStatus.NOT_APPROVED
        run.error_message = 'Production run cancelled by user'
        run_repository.update(run)
        return True

    async def resume_run(self, run_id: str, *, expected_revision=None) -> Optional[ProductionRun]:
        """
        Resumes an unfinished run from its persisted state across process restarts.
        Skips already completed stages and resumes from the first pending/failed stage.
        """
        from production.remote_render import remote_render_enabled, load_remote_run
        if remote_render_enabled():
            remote = await asyncio.to_thread(load_remote_run, run_id)
            if remote:
                if expected_revision is not None and remote.review_revision != expected_revision:
                    raise ValueError('STALE_RUN_REVISION')
                run_repository.update(remote)
                return remote
        run = run_repository.get(run_id)
        if not run:
            return None
        if expected_revision is not None and run.review_revision != expected_revision:
            raise ValueError('STALE_RUN_REVISION')
        from production.execution_intent import validate_resume
        validate_resume(run)
        logger.info("Resuming production run %s from status %s", run_id, run.status)
        await self._execute_pipeline(run_id)
        return run_repository.get(run_id)

    # -----------------------------------------------------------------------
    # Dependency Invalidation Logic (Spec 03 - Section 5)
    # -----------------------------------------------------------------------
    def invalidate_for_change(self, run_id: str, change_type: str) -> List[str]:
        """
        Applies canonical dependency invalidation rules:
        - visuals_changed: invalidates visual_planning, asset_resolution, editor_planning, timeline_compose, final_qc.
        - voice_changed: invalidates tts_timing, editor_planning, timeline_compose, final_qc.
        - script_changed: invalidates everything from visual_planning onward + tts.
        """
        run = run_repository.get(run_id)
        if not run:
            return []
        run = run.model_copy(deep=True)

        invalidated_stages: List[str] = []

        if change_type == "visuals_changed":
            invalidated_stages = ["visual_planning", "asset_resolution", "editor_planning", "timeline_compose", "final_qc"]
        elif change_type == "voice_changed":
            invalidated_stages = ["tts_timing", "editor_planning", "timeline_compose", "final_qc"]
        elif change_type == "script_changed":
            invalidated_stages = ["script_quality_gate", "visual_planning", "asset_resolution", "editor_planning", "tts_timing", "timeline_compose", "final_qc"]

        if invalidated_stages:
            invalidated_stages.insert(invalidated_stages.index('final_qc'), 'render_handoff')
        # Reset receipts as well as labels; old approval cannot authorize new bytes.
        for stg_name in invalidated_stages:
            stage = next((s for s in run.stages if s.stage_name == stg_name), None)
            if stage:
                stage.status, stage.execution_mode, stage.is_cached = StageStatus.PENDING, 'NOT_RUN', False
                stage.output_json = stage.output_hash = stage.input_hash = stage.error_code = None

        if invalidated_stages:
            from production.contracts import PublicationStatus
            run.review_revision += 1
            run.human_review = run.render_artifact = run.quality_report = None
            run.output_video_url = run.quality_score = None
            run.blocker_count = 0
            run.publication_status = PublicationStatus.NOT_APPROVED
            run.status = ProductionRunStatus.EDITOR_PLAN_READY
            run_repository.update(run)
        return invalidated_stages

    # -----------------------------------------------------------------------
    # Stage Execution with Idempotency & Caching
    # -----------------------------------------------------------------------
    def _stage_input(self, run: ProductionRun, name: str) -> Dict[str, Any]:
        from production.pipeline_stages import STAGE_VERSION
        request = run.request.model_dump(mode="json")
        keys = {
            "input_normalization": list(request),
            "source_ingest": ["sources"], "scene_retrieval": ["instruction"],
            "research_story": ["instruction", "target_duration_sec", "format", "language"],
            "script_generation": ["input_mode", "raw_script", "structured_payload", "language", "target_duration_sec", "channel_profile_id"],
            "script_quality_gate": ["target_duration_sec", "channel_profile_id"],
            "visual_planning": ["channel_profile_id"], "asset_resolution": ["sources", "channel_profile_id"],
            "tts_timing": ["language", "overrides", "channel_profile_id"],
            "timeline_compose": ["input_mode", "structured_payload"],
        }.get(name, [])
        if name in {"research_story", "visual_planning", "asset_resolution", "render_handoff"} and (
            run.request.overrides.get("editorial_schedule") or run.request.overrides.get("require_remote_render")
        ):
            keys = [*keys, "overrides"]
        artifacts = {}
        if name == 'render_handoff':
            artifacts['editor_plan'] = run.editor_plan.model_dump(mode='json') if run.editor_plan else None
        if name == 'final_qc':
            artifacts['artifact'] = run.render_artifact.model_dump(mode='json') if run.render_artifact else None
        if name == 'tts_timing':
            artifacts['script'] = run.script_plan.model_dump(mode='json') if run.script_plan else None
        return {"version": STAGE_VERSION, "stage": name, 'artifacts': artifacts,
                "request": {key: request.get(key) for key in keys},
                "dependencies": {key: next((s.output_hash for s in run.stages if s.stage_name == key), None)
                                 for key in STAGE_DEPENDENCIES[name]}}

    async def _run_stage_idempotent(self, run_id: str, stage_name: str,
                                    stage_input_data: Any, target_progress: int, *, operation=None, repository=None,
                                    remote_handoff=None) -> Dict[str, Any]:
        import inspect
        from production.pipeline_stages import ScheduledIdeaAlreadyUsed, STAGE_VERSION, execute_stage, validate_output, skip_reason
        from production.provider_routing import capture_provider_events
        from production.blocking import run_blocking
        repository = repository if repository is not None else run_repository
        run = repository.get(run_id)
        if not run:
            raise ValueError("Run not found in this organization")
        run = run.model_copy(deep=True)
        stage = next((s for s in run.stages if s.stage_name == stage_name), None)
        if stage is None or stage_name not in ORDERED_STAGES:
            raise ValueError("Unknown stage")
        digest = self.compute_input_hash(stage_input_data)
        revision = run.review_revision
        request_hash = self.compute_input_hash(run.request.model_dump(mode="json"))
        if stage.status in (StageStatus.COMPLETED, StageStatus.SKIPPED):
            try:
                if stage.output_version != STAGE_VERSION or stage.input_hash != digest or stage.output_json is None:
                    raise ValueError("CHECKPOINT_UNVERIFIED_OR_INPUT_CHANGED: explicit retry is required")
                if stage.output_hash != self.compute_input_hash(stage.output_json):
                    raise ValueError("CHECKPOINT_OUTPUT_CHANGED: explicit retry is required")
                if stage.status == StageStatus.COMPLETED:
                    await run_blocking(validate_output, run.model_copy(deep=True), stage_name, stage.output_json)
            except Exception:
                stage.status, stage.execution_mode, stage.is_cached = StageStatus.FAILED, 'NOT_RUN', False
                stage.error_code = 'CHECKPOINT_INVALID'
                run.status = ProductionRunStatus.FAILED
                run.error_message = f'Không thể dùng lại kết quả bước {stage_name}; cần kiểm tra hoặc thử lại.'
                repository.update(run)
                raise
            stage.is_cached = True
            stage.execution_mode = "CACHED" if stage.status == StageStatus.COMPLETED else "NOT_RUN"
            if stage_name == 'final_qc' and stage.result_status:
                run.status = stage.result_status
            run.progress_pct, run.current_stage = target_progress, stage_name
            repository.update(run)
            return stage.output_json
        stage.status, stage.is_cached, stage.execution_mode = StageStatus.RUNNING, False, "NOT_RUN"
        stage.input_hash, stage.output_version = digest, STAGE_VERSION
        stage.attempt_id = uuid.uuid4().hex
        stage.output_json = stage.output_hash = stage.error_code = None
        stage.provider_events = []
        run.current_stage = stage_name
        run.progress_pct = min(run.progress_pct, max(0, target_progress - 1))
        repository.update(run)
        attempt = stage.attempt_id
        started = time.perf_counter()
        provider_events = []
        try:
            reason = skip_reason(run, stage_name)
            if reason:
                output = {"items": [], "skip_reason": reason}
                stage.status = StageStatus.SKIPPED
            else:
                key = f"{run_id}:{stage_name}"
                self._stage_execution_counts[key] = self._stage_execution_counts.get(key, 0) + 1
                from production.gemini_budget import provider_budget_execution
                with capture_provider_events() as provider_events, provider_budget_execution(run_id, revision, stage_name, attempt):
                    output = (
                        operation(run) if operation else execute_stage(run, stage_name, self, remote_handoff=remote_handoff)
                    )
                    if inspect.isawaitable(output):
                        output = await output
                await run_blocking(validate_output, run, stage_name, output)
                stage.status, stage.execution_mode = StageStatus.COMPLETED, "REAL"
            latest = repository.get(run_id)
            latest_stage = next((s for s in latest.stages if s.stage_name == stage_name), None) if latest else None
            if (not latest or latest.review_revision != revision or latest_stage is None or latest_stage.attempt_id != attempt
                    or latest_stage.status != StageStatus.RUNNING
                    or latest.status == ProductionRunStatus.CANCELLED
                    or self.compute_input_hash(latest.request.model_dump(mode="json")) != request_hash):
                raise ValueError("STALE_STAGE_RESULT")
            stage.output_json = output
            stage.output_hash = self.compute_input_hash(output)
            stage.duration_ms = int((time.perf_counter() - started) * 1000)
            stage.error_code = None
            stage.provider_events = provider_events
            for event in provider_events:
                if event['outcome'] == 'RETURNED':
                    run.provider_execution[event['role']] = ('LOCAL_FALLBACK' if event['fallback_reason']
                        else 'SDK_RETURNED' if event['provider'].startswith('Gemini') else 'LOCAL_OR_CUSTOM')
            stage.result_status = run.status
            run.progress_pct = target_progress
            if stage_name == "script_generation" and run.script_plan is not None and run.original_script_plan is None:
                run.original_script_plan = run.script_plan.model_copy(deep=True)
            if stage_name == "script_quality_gate":
                run.editorial_learning_record = self._learning_record_from_gate(run)
            repository.update_stage_result(run, stage_name, revision, attempt)
            return output
        except (Exception, asyncio.CancelledError) as error:
            latest = repository.get(run_id)
            current = next((s for s in latest.stages if s.stage_name == stage_name), None) if latest else None
            if (latest and latest.review_revision == revision and current and current.attempt_id == attempt
                    and current.status == StageStatus.RUNNING
                    and latest.status != ProductionRunStatus.CANCELLED):
                failed = latest.model_copy(deep=True)
                current = next(s for s in failed.stages if s.stage_name == stage_name)
                current.status, current.execution_mode = StageStatus.FAILED, "NOT_RUN"
                current.output_json = current.output_hash = None
                current.provider_events = provider_events
                current.error_code = "STAGE_CANCELLED" if isinstance(error, asyncio.CancelledError) else type(error).__name__
                if isinstance(error, ScheduledIdeaAlreadyUsed):
                    current.error_code = error.code
                failed.status = ProductionRunStatus.CANCELLED if isinstance(error, asyncio.CancelledError) else ProductionRunStatus.FAILED
                failed.error_message = f"Stage {stage_name} failed: {error}"
                repository.update(failed)
            raise

    async def retry_stage(self, run_id: str, stage_name: str) -> None:
        from production.blocking import run_blocking
        from production.remote_render import remote_render_enabled, load_remote_run
        from production.pipeline_stages import STAGE_VERSION
        from production.pipeline_stages import validate_output
        from production.contracts import PublicationStatus
        run = run_repository.get(run_id)
        if not run or stage_name not in ORDERED_STAGES:
            raise ValueError("Run or stage not found")
        if self._execution_locks.get(run_id) and self._execution_locks[run_id].locked():
            raise ValueError("RUN_EXECUTION_BUSY")
        if remote_render_enabled() and await asyncio.to_thread(load_remote_run, run_id):
            raise ValueError("REMOTE_RENDER_REQUIRES_RECONCILIATION: use the worker recovery flow")
        reset = {stage_name}
        for name in ORDERED_STAGES:
            if reset.intersection(STAGE_DEPENDENCIES[name]):
                reset.add(name)
        # A downstream retry cannot silently rebuild missing/unverified upstream
        # results and incur unrelated provider side effects.
        for name in ORDERED_STAGES[:ORDERED_STAGES.index(stage_name)]:
            if name in reset:
                continue
            checkpoint = next((s for s in run.stages if s.stage_name == name), None)
            if not checkpoint or checkpoint.status not in (StageStatus.COMPLETED, StageStatus.SKIPPED) or checkpoint.output_version != STAGE_VERSION:
                raise ValueError(f"UPSTREAM_CHECKPOINT_REQUIRED: {name}")
            if checkpoint.output_json is None or checkpoint.output_hash != self.compute_input_hash(checkpoint.output_json):
                raise ValueError(f'UPSTREAM_CHECKPOINT_INVALID: {name}')
            if checkpoint.status == StageStatus.COMPLETED:
                await run_blocking(validate_output, run.model_copy(deep=True), name, checkpoint.output_json)
        run = run.model_copy(deep=True)
        for stage in run.stages:
            if stage.stage_name in reset:
                stage.status, stage.execution_mode, stage.is_cached = StageStatus.PENDING, "NOT_RUN", False
                stage.output_json = stage.output_hash = stage.input_hash = stage.error_code = None
        run.review_revision += 1
        run.human_review = run.quality_report = None
        run.quality_score = None
        run.blocker_count = 0
        run.publication_status = PublicationStatus.NOT_APPROVED
        if "render_handoff" in reset:
            run.render_artifact = None
            run.output_video_url = None
        run.status = ProductionRunStatus.INPUT_NORMALIZED
        run.error_message = None
        from production.execution_intent import bind_execution_intent
        bind_execution_intent(run, reset)
        run_repository.update(run)
        await self._execute_pipeline(run_id, selected_stages=reset)

    async def _execute_pipeline(self, run_id: str, selected_stages=None) -> None:
        from contextlib import nullcontext
        from production.tenant_scope import current_scope, production_scope
        run = run_repository.get(run_id)
        if not run:
            return
        lock = self._execution_locks.setdefault(run_id, threading.Lock())
        if not lock.acquire(blocking=False):
            raise ValueError('RUN_EXECUTION_BUSY')
        try:
            from production.execution_intent import bind_execution_intent, execution_stages
            if selected_stages is not None:
                run = run.model_copy(deep=True)
                selected_stages = bind_execution_intent(run, selected_stages)
                run_repository.update(run)
            else:
                selected_stages = execution_stages(run)
            subject = current_scope().subject if current_scope() else None
            with production_scope(run.organization_id, subject) if run.organization_id else nullcontext():
                await self._execute_pipeline_scoped(run_id, selected_stages=selected_stages)
        finally:
            lock.release()

    async def _execute_pipeline_scoped(self, run_id: str, selected_stages=None, *, repository=None, remote_handoff=None) -> None:
        repository = repository if repository is not None else run_repository
        accepted_revision = repository.get(run_id).review_revision
        if repository.get(run_id).status in {ProductionRunStatus.APPROVED, ProductionRunStatus.CANCELLED}:
            return
        try:
            for name in ORDERED_STAGES:
                if selected_stages is not None and name not in selected_stages:
                    continue
                run = repository.get(run_id)
                if not run or run.status == ProductionRunStatus.CANCELLED:
                    return
                await self._run_stage_idempotent(
                    run_id, name, self._stage_input(run, name), STAGE_PROGRESS_MAP[name],
                    repository=repository, remote_handoff=remote_handoff,
                )
                run = repository.get(run_id)
                if name == "render_handoff":
                    stage = next(s for s in run.stages if s.stage_name == name)
                    if stage.output_json and stage.output_json.get('remote_job_id'):
                        return  # Remote completion owns final QC, even on a replay.
            run = repository.get(run_id).model_copy(deep=True)
            run.current_stage, run.progress_pct = "completed", 100
            run.error_message = None
            repository.update(run)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if str(error) == 'STALE_STAGE_RESULT':
                return  # A newer edit/worker receipt owns the state now.
            run = repository.get(run_id)
            if run and run.review_revision == accepted_revision and run.status not in (ProductionRunStatus.FAILED, ProductionRunStatus.CANCELLED):
                failed = run.model_copy(deep=True)
                failed.status, failed.error_message = ProductionRunStatus.FAILED, str(error)
                repository.update(failed)
            logger.warning("Production pipeline failed for %s (%s)", run_id, type(error).__name__)

    async def _generate_editor_plan(self, run: ProductionRun) -> EditorPlan:
        """Constructs draft EditorPlan structure grounded in canonical ScriptPlan and resolved assets."""
        plan_id = f"plan_{uuid.uuid4().hex[:8]}"
        instruction = run.request.instruction or "Video tự động"

        if run.script_plan and run.script_plan.scenes:
            scenes: List[ScenePlan] = []
            for scn in run.script_plan.scenes:
                scene_id_key = f"scene_{scn.scene_index:03d}"
                dur = scn.estimated_speech_duration_sec if scn.estimated_speech_duration_sec > 0 else 4.0

                # Look up resolved assets for this scene
                scene_resolutions = (
                    [r for r in run.resolved_assets.resolutions if r.scene_id == scene_id_key]
                    if run.resolved_assets else []
                )

                shots: List[ShotPlan] = []
                if scene_resolutions:
                    for res in scene_resolutions:
                        cand = res.selected_candidate
                        if cand:
                            shot_dur = cand.duration_sec if cand.duration_sec > 0 else round(dur / max(1, len(scene_resolutions)), 2)
                            shots.append(
                                ShotPlan(
                                    shot_id=f"shot_{scn.scene_index:02d}_{res.shot_order:02d}",
                                    asset_id=cand.asset_id,
                                    source_id=cand.source_id,
                                    asset_start_sec=cand.start_sec,
                                    asset_end_sec=cand.end_sec or shot_dur,
                                    duration_sec=shot_dur,
                                    visual_role="hook" if (scn.scene_index == 1 and res.shot_order == 1) else "process",
                                    match_score=cand.composite_score,
                                )
                            )

                if not shots:
                    src_id = run.request.sources[0].source_id if run.request.sources else "stock_source_01"
                    shots.append(
                        ShotPlan(
                            shot_id=f"shot_{scn.scene_index:02d}_01",
                            asset_id=f"asset_scn_{scn.scene_index:02d}",
                            source_id=src_id,
                            asset_start_sec=0.0,
                            asset_end_sec=dur,
                            duration_sec=dur,
                            visual_role="hook" if scn.scene_index == 1 else "process",
                            match_score=0.90,
                        )
                    )

                scenes.append(
                    ScenePlan(
                        scene_id=f"scn_{scn.scene_index:02d}",
                        narration=scn.narration,
                        actual_duration_sec=None,  # CANONICAL TIMING SOURCE: Strictly measured downstream after TTS via ffprobe
                        shots=shots,
                    )
                )
            return EditorPlan(plan_id=plan_id, script_version="1.0-script-grounded", scenes=scenes)

        scenes: List[ScenePlan] = [
            ScenePlan(
                scene_id="scn_01_hook",
                narration=f"Khám phá bí mật đằng sau: {instruction[:60]}!",
                actual_duration_sec=None,  # CANONICAL TIMING SOURCE: None until measured by TTS ffprobe
                shots=[
                    ShotPlan(
                        shot_id="shot_01",
                        asset_id="asset_hook_reveal",
                        source_id=run.request.sources[0].source_id if run.request.sources else "stock_source_01",
                        asset_start_sec=0.0,
                        asset_end_sec=3.2,
                        duration_sec=3.2,
                        visual_role="hook",
                        match_score=0.92,
                    )
                ],
            ),
            ScenePlan(
                scene_id="scn_02_body",
                narration="Từng công đoạn sản xuất đều đòi hỏi độ chính xác và kỹ thuật xử lý vật liệu tỉ mỉ.",
                actual_duration_sec=None,  # CANONICAL TIMING SOURCE: None until measured by TTS ffprobe
                shots=[
                    ShotPlan(
                        shot_id="shot_02",
                        asset_id="asset_body_process",
                        source_id=run.request.sources[0].source_id if run.request.sources else "stock_source_02",
                        asset_start_sec=0.0,
                        asset_end_sec=4.8,
                        duration_sec=4.8,
                        visual_role="process",
                        match_score=0.88,
                    )
                ],
            ),
            ScenePlan(
                scene_id="scn_03_outro",
                narration="Đăng ký theo dõi để không bỏ lỡ những video khám phá kỹ thuật độc đáo tiếp theo!",
                actual_duration_sec=3.5,
                shots=[
                    ShotPlan(
                        shot_id="shot_03",
                        asset_id="asset_outro_cta",
                        source_id=run.request.sources[0].source_id if run.request.sources else "stock_source_03",
                        asset_start_sec=0.0,
                        asset_end_sec=3.5,
                        duration_sec=3.5,
                        visual_role="outro",
                        match_score=0.90,
                    )
                ],
            ),
        ]

        return EditorPlan(plan_id=plan_id, script_version="1.0-draft", scenes=scenes)


    def _generate_honest_quality_report(
        self,
        run_id: str,
        editor_plan: EditorPlan,
        run: Optional[ProductionRun] = None,
    ) -> QualityReport:
        """
        Quality Report Must Not Lie (Section 4 & Section 13):
        Evaluates real visual score from visual coverage ratio, average match score,
        and clean stock / rights status.
        Evaluates real edit score from timeline drift, valid duration pacing, and trim bounds.
        """
        visual_score = None
        edit_score = None
        evaluated_axes: List[str] = []
        warnings: List[str] = []
        blockers: List[str] = []

        if run and run.resolved_assets:
            res = run.resolved_assets
            coverage = res.visual_coverage_ratio
            avg_match = res.average_match_score
            clean_status = 1.0 if (res.duplicate_count == 0 and res.rights_blocker_count == 0) else 0.5
            visual_score = round(0.40 * coverage + 0.30 * avg_match + 0.30 * clean_status, 3)
            evaluated_axes.append("visual")

            if res.rights_blocker_count > 0:
                blockers.append(f"{res.rights_blocker_count} assets rejected due to BLOCKED commercial rights.")
            if res.unresolved_count > 0:
                warnings.append(f"{res.unresolved_count} shots unresolved; defaulted to graphic fallback.")
            if coverage < 0.90:
                warnings.append(f"Visual coverage ratio ({coverage:.2f}) below optimal threshold 0.90.")
        else:
            warnings.append("Visual assets unverified.")

        # Phase 5: Real Edit Quality Score
        if editor_plan and editor_plan.scenes:
            drift = editor_plan.timeline_drift_ms if editor_plan.timeline_drift_ms is not None else 0.0
            drift_score = 1.0 if drift <= 100.0 else max(0.0, 1.0 - (drift - 100.0) / 500.0)

            all_shots = [sh for s in editor_plan.scenes for sh in s.shots]
            pacing_valid = (
                all(1.0 <= (sh.target_duration_seconds or sh.duration_sec or 0) <= 8.0 for sh in all_shots)
                if all_shots
                else True
            )
            pacing_score = 1.0 if pacing_valid else 0.85

            trim_valid = (
                all((sh.asset_trim_start or 0) < (sh.asset_trim_end or 10.0) for sh in all_shots)
                if all_shots
                else True
            )
            trim_score = 1.0 if trim_valid else 0.70

            edit_score = round(0.40 * drift_score + 0.30 * pacing_score + 0.30 * trim_score, 3)
            evaluated_axes.append("edit")

            if drift > 100.0:
                warnings.append(f"Timeline drift ({drift:.1f}ms) exceeds broadcast standard 100ms.")

        return QualityReport(
            report_id=f"qc_{uuid.uuid4().hex[:8]}",
            run_id=run_id,
            stage_name="final_qc",
            overall_status=QualityStatus.NOT_EVALUATED,
            score=None,
            blocker_count=len(blockers),
            warning_count=len(warnings),
            content_score=None,     # NOT_EVALUATED
            story_score=None,       # NOT_EVALUATED
            visual_score=visual_score,  # REAL in Phase 4
            edit_score=edit_score,      # Backward-compatible alias
            timeline_conformance_score=edit_score,  # Pre-Phase-6 Deterministic Timeline Conformance
            technical_score=None,   # NOT_EVALUATED
            rights_score=None,      # NOT_EVALUATED
            evaluated_axes=evaluated_axes,
            warnings=warnings,
            blockers=blockers,
            evaluator_disclaimer="No evaluators executed for final semantic QC (Honest Stub) - Evaluated Visual and Edit axes (Phase 5 Deterministic Engine); Final semantic QC engine arrives in Phase 6",
            details={
                "foundation_status": "EDITOR_PLAN_READY",
                "evaluated_axes_count": len(evaluated_axes),
                "total_axes_count": 6,
                "visual_coverage_ratio": run.resolved_assets.visual_coverage_ratio if (run and run.resolved_assets) else 0.0,
                "timeline_drift_ms": editor_plan.timeline_drift_ms if editor_plan else 0.0,
            },
        )

    # -----------------------------------------------------------------------
    # Partial Regeneration & Locking Methods (Spec Section 5 & 16)
    # -----------------------------------------------------------------------
    async def regenerate_visual(self, run_id: str, scene_id: Optional[str] = None) -> EditorPlan:
        """
        Partial visual regeneration:
        - Invalidate visual stages (does NOT touch TTS audio or its timings).
        - Re-resolves visual candidates for the given scene (or whole run).
        - Re-runs build_final_editor_plan using the existing TTS audio durations.
        """
        run = run_repository.get(run_id)
        if not run or not run.script_plan or not run.editor_plan:
            raise ValueError(f"Run {run_id} does not have required plans for visual regeneration")

        previous_resolutions = run.resolved_assets.model_copy(deep=True) if run.resolved_assets else None
        scoped_visual_plan = run.visual_plan.model_copy(deep=True)
        locked_keys = {(r.scene_id, r.shot_order) for r in previous_resolutions.resolutions
                       if r.selected_candidate and r.selected_candidate.is_locked} if previous_resolutions else set()
        scoped_visual_plan.intents = [v for v in scoped_visual_plan.intents
            if (not scene_id or v.scene_id == scene_id) and (v.scene_id, v.shot_order) not in locked_keys]
        self.invalidate_for_change(run_id, "visuals_changed")
        run = run_repository.get(run_id)

        chan_prof = getattr(run.request, "channel_profile", None)
        if chan_prof is None and run.request.channel_profile_id:
            from production.channel_profile import channel_profile_registry
            chan_prof = channel_profile_registry.get_profile(run.request.channel_profile_id).model_dump(mode="json")
        resolution_result = await asset_resolver.resolve_visual_plan(
            visual_plan=scoped_visual_plan,
            user_sources=run.request.sources,
            channel_profile=chan_prof,
            run_id=run_id,
        )
        if previous_resolutions:
            replacements = {(r.scene_id, r.shot_order): r for r in resolution_result.resolutions}
            resolution_result.resolutions = [replacements.get((r.scene_id, r.shot_order), r) for r in previous_resolutions.resolutions]
        run.resolved_assets = resolution_result

        # Build TTS results from existing scene audio
        tts_results = []
        for scn in run.editor_plan.scenes:
            dur = scn.actual_duration_seconds or scn.actual_duration_sec or 4.0
            tts_results.append(
                SceneTTSResult(
                    scene_id=scn.scene_id,
                    audio_asset_id=scn.audio_asset_id or f"voice_{scn.scene_id}",
                    audio_file_path=scn.audio_file_path or "",
                    actual_duration_seconds=dur,
                    provider="cached_voice",
                    voice_code="vi-VN-NamMinhNeural",
                    voice_rate=self._voice_rate_for_run(run),
                )
            )

        locked_shots = {}
        for scn in run.editor_plan.scenes:
            for sh in scn.shots:
                if sh.is_locked or (scene_id and scn.scene_id != scene_id):
                    locked_shots[sh.shot_id] = sh

        final_plan = editor_planner.build_final_editor_plan(
            script_plan=run.script_plan,
            resolved_assets=resolution_result,
            tts_results=tts_results,
            visual_plan=run.visual_plan,
            run_id=run_id,
            locked_shots=locked_shots,
        )
        run.editor_plan = final_plan
        run.manual_interventions.append(
            ManualInterventionRecord(
                run_id=run_id,
                intervention_type=ManualInterventionType.VISUAL_CHANGED,
                description=f"Operator regenerated visual plan for scene: {scene_id or 'all'}",
                operator_id="operator",
            )
        )
        run_repository.set_editor_plan(run_id, final_plan)
        run_repository.update(run)
        return final_plan

    async def regenerate_voice(self, run_id: str, scene_id: Optional[str] = None) -> EditorPlan:
        """
        Partial voice regeneration:
        - Re-synthesizes TTS audio for the given scene (or whole run).
        - Reconciles editor timeline and shot durations to the new actual audio duration.
        - Keeps existing resolved assets and locked shots.
        - Does NOT re-run visual planning or asset search.
        """
        run = run_repository.get(run_id)
        if not run or not run.script_plan or not run.resolved_assets:
            raise ValueError(f"Run {run_id} does not have required plans for voice regeneration")

        self.invalidate_for_change(run_id, "voice_changed")
        run = run_repository.get(run_id)

        req_lang = (getattr(run.request, "language", "") or "vi").strip().lower()
        default_voice = "en-US-ChristopherNeural" if req_lang.startswith("en") else "vi-VN-NamMinhNeural"
        voice_code = (
            getattr(run.request, "voice_code", None)
            or getattr(run.request, "voice", None)
            or default_voice
        )

        scenes_to_synth = run.script_plan.scenes
        if scene_id:
            target_scene = next(
                (s for s in run.script_plan.scenes if s.scene_id == scene_id or f"scene_{s.scene_index:03d}" == scene_id),
                None,
            )
            if target_scene:
                scenes_to_synth = [target_scene]

        fresh_tts_results = await tts_service.synthesize_script(
            scenes=scenes_to_synth,
            voice_code=voice_code,
            voice_rate=self._voice_rate_for_run(run),
            run_id=run_id,
        )
        tts_map = {r.scene_id: r for r in fresh_tts_results}

        combined_tts_results = []
        for scn in run.script_plan.scenes:
            s_id = scn.scene_id or f"scene_{scn.scene_index:03d}"
            if s_id in tts_map:
                combined_tts_results.append(tts_map[s_id])
            elif run.editor_plan:
                prev_scn = next((s for s in run.editor_plan.scenes if s.scene_id == s_id), None)
                if prev_scn:
                    combined_tts_results.append(
                        SceneTTSResult(
                            scene_id=s_id,
                            audio_asset_id=prev_scn.audio_asset_id or f"voice_{s_id}",
                            audio_file_path=prev_scn.audio_file_path or "",
                            actual_duration_seconds=prev_scn.actual_duration_seconds or 4.0,
                            provider="cached_voice",
                            voice_code=voice_code,
                            voice_rate=self._voice_rate_for_run(run),
                        )
                    )

        if not combined_tts_results:
            combined_tts_results = fresh_tts_results

        locked_shots = {}
        if run.editor_plan:
            for scn in run.editor_plan.scenes:
                for sh in scn.shots:
                    if sh.is_locked:
                        locked_shots[sh.shot_id] = sh

        final_plan = editor_planner.build_final_editor_plan(
            script_plan=run.script_plan,
            resolved_assets=run.resolved_assets,
            tts_results=combined_tts_results,
            visual_plan=run.visual_plan,
            run_id=run_id,
            locked_shots=locked_shots,
        )
        run.editor_plan = final_plan
        run.manual_interventions.append(
            ManualInterventionRecord(
                run_id=run_id,
                intervention_type=ManualInterventionType.VOICE_REGENERATED,
                description=f"Operator regenerated voiceover audio for scene: {scene_id or 'all'}",
                operator_id="operator",
            )
        )
        run_repository.set_editor_plan(run_id, final_plan)
        run_repository.update(run)
        return final_plan

    def lock_shot(self, run_id: str, scene_id: str, shot_id: str, is_locked: bool = True) -> bool:
        """Locks or unlocks a shot in the editor plan."""
        run = run_repository.get(run_id)
        if not run or not run.editor_plan:
            raise ValueError(f"Editor plan not found for run {run_id}")

        found = False
        for scn in run.editor_plan.scenes:
            if scn.scene_id == scene_id or not scene_id:
                for sh in scn.shots:
                    if sh.shot_id == shot_id:
                        sh.is_locked = is_locked
                        found = True
        if found:
            run.manual_interventions.append(
                ManualInterventionRecord(
                    run_id=run_id,
                    intervention_type=ManualInterventionType.ASSET_LOCKED,
                    description=f"Operator set is_locked={is_locked} on shot {shot_id}",
                    operator_id="operator",
                )
            )
            run_repository.set_editor_plan(run_id, run.editor_plan)
            run_repository.update(run)
        return found


# Global accessor
orchestrator = ProductionOrchestrator()
