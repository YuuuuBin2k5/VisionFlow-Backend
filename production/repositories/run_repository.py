"""
Development Run Repository Adapter for VisionFlow Auto Production System
Implements ProductionRunRepositoryInterface using local JSON file persistence.
Survives process restart. Marked as DEVELOPMENT ADAPTER.
"""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional
from production.contracts import (
    EditorPlan,
    ProductionRun,
    ProductionRunStatus,
    ProductionStageRun,
    QualityReport,
    StageStatus,
)
from production.repositories.base import ProductionRunRepositoryInterface
from production.tenant_scope import current_scope, owns


STORAGE_DIR = Path(__file__).resolve().parent.parent / ".runs_storage"
STORAGE_DIR.mkdir(exist_ok=True, parents=True)


class DevelopmentRunRepository(ProductionRunRepositoryInterface):
    """
    DEVELOPMENT ADAPTER: Local JSON file storage with in-memory write-through cache.
    Ensures runs survive process restarts during local dev and testing.
    """
    _instance: Optional[DevelopmentRunRepository] = None
    _runs: Dict[str, ProductionRun] = {}
    _write_lock = threading.RLock()

    def __new__(cls) -> DevelopmentRunRepository:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._load_persisted()
        return cls._instance

    def _get_file_path(self, run_id: str) -> Path:
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', run_id):
            raise ValueError('Invalid run ID')
        return STORAGE_DIR / f"{run_id}.json"

    def _persist(self, run: ProductionRun) -> None:
        if not owns(run.organization_id):
            raise PermissionError('Run does not belong to the active organization')
        try:
            file_path = self._get_file_path(run.id)
            tmp_path = file_path.with_suffix(".tmp")
            snapshot = run.model_dump(mode='json')
            # API serialization excludes the local path; private persistence must
            # retain it so restart can verify/play the same accepted artifact.
            if run.render_artifact:
                snapshot['render_artifact']['internal_file_path'] = run.render_artifact.internal_file_path
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, ensure_ascii=False, indent=2)
            import os
            os.replace(tmp_path, file_path)
        except Exception as e:
            raise OSError(f'Could not persist production run {run.id}') from e

    def _load_persisted(self) -> None:
        try:
            for file_path in STORAGE_DIR.glob("*.json"):
                try:
                    with open(file_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        run = ProductionRun.model_validate(data)
                        self._runs[run.id] = run
                except Exception:
                    continue
        except Exception as e:
            print(f"[DevelopmentRunRepository] Warning: error reading persisted runs: {e}")

    def create(self, run: ProductionRun) -> ProductionRun:
        scope = current_scope()
        if scope:
            existing = self._stored(run.id)
            if existing and not owns(existing.organization_id):
                raise PermissionError('Existing run ownership cannot be changed')
            if run.organization_id and not owns(run.organization_id):
                raise PermissionError('Run organization cannot be changed')
            run.organization_id = scope.organization_id
        self._persist(run)
        self._runs[run.id] = run
        return run

    def _stored(self, run_id: str) -> Optional[ProductionRun]:
        # Always check disk if not in memory or to verify restart survival
        if run_id not in self._runs:
            file_path = self._get_file_path(run_id)
            if file_path.exists():
                try:
                    with open(file_path, "r", encoding="utf-8") as f:
                        self._runs[run_id] = ProductionRun.model_validate(json.load(f))
                except Exception:
                    pass
        return self._runs.get(run_id)

    def get(self, run_id: str) -> Optional[ProductionRun]:
        run = self._stored(run_id)
        return run if run and owns(run.organization_id) else None

    def list_all(self, limit: int = 50) -> List[ProductionRun]:
        limit_val = int(limit) if limit is not None else 50
        sorted_runs = sorted((r for r in self._runs.values() if owns(r.organization_id)), key=lambda r: r.created_at, reverse=True)
        return sorted_runs[:limit_val]

    def find_resumable_runs(self) -> List[ProductionRun]:
        """Returns runs that were interrupted or left unfinished prior to terminal states."""
        terminal_states = {
            ProductionRunStatus.READY,
            ProductionRunStatus.APPROVED,
            ProductionRunStatus.FAILED,
            ProductionRunStatus.CANCELLED,
            ProductionRunStatus.CHANGES_REQUESTED,
        }
        resumable = [
            r for r in self._runs.values()
            if owns(r.organization_id) and r.status not in terminal_states
        ]
        return sorted(resumable, key=lambda r: r.created_at, reverse=True)

    def update_status(
        self,
        run_id: str,
        status: ProductionRunStatus,
        current_stage: Optional[str] = None,
        progress_pct: Optional[int] = None,
        error_message: Optional[str] = None,
    ) -> Optional[ProductionRun]:
        run = self.get(run_id)
        if not run:
            return None
        run.status = status
        run.updated_at = datetime.now(timezone.utc)
        if current_stage is not None:
            run.current_stage = current_stage
        if progress_pct is not None:
            run.progress_pct = max(0, min(100, progress_pct))
        if error_message is not None:
            run.error_message = error_message
        self._persist(run)
        return run

    def add_stage(self, run_id: str, stage: ProductionStageRun) -> Optional[ProductionRun]:
        run = self.get(run_id)
        if not run:
            return None
        existing_idx = next((i for i, s in enumerate(run.stages) if s.stage_name == stage.stage_name), None)
        if existing_idx is not None:
            run.stages[existing_idx] = stage
        else:
            run.stages.append(stage)
        run.updated_at = datetime.now(timezone.utc)
        self._persist(run)
        return run

    def update_stage_status(
        self,
        run_id: str,
        stage_name: str,
        status: StageStatus,
        output_json: Optional[Dict] = None,
        error_code: Optional[str] = None,
        duration_ms: Optional[int] = None,
        is_cached: bool = False,
    ) -> Optional[ProductionRun]:
        run = self.get(run_id)
        if not run:
            return None
        stage = next((s for s in run.stages if s.stage_name == stage_name), None)
        if stage:
            stage.status = status
            stage.is_cached = is_cached
            if is_cached:
                stage.execution_mode = "CACHED"
            if output_json is not None:
                stage.output_json = output_json
            if error_code is not None:
                stage.error_code = error_code
            if duration_ms is not None:
                stage.duration_ms = duration_ms
            run.updated_at = datetime.now(timezone.utc)
            self._persist(run)
        return run

    def set_editor_plan(self, run_id: str, editor_plan: EditorPlan) -> Optional[ProductionRun]:
        run = self.get(run_id)
        if not run:
            return None
        run.editor_plan = editor_plan
        run.updated_at = datetime.now(timezone.utc)
        self._persist(run)
        return run

    def set_quality_report(self, run_id: str, quality_report: QualityReport) -> Optional[ProductionRun]:
        run = self.get(run_id)
        if not run:
            return None
        run.quality_report = quality_report
        run.quality_score = quality_report.score
        run.blocker_count = quality_report.blocker_count
        run.updated_at = datetime.now(timezone.utc)
        self._persist(run)
        return run

    def update(self, run: ProductionRun) -> ProductionRun:
        with self._write_lock:
            return self._update_locked(run)

    def update_stage_result(self, run: ProductionRun, stage_name: str, expected_revision: int, attempt_id: str) -> ProductionRun:
        """Process-local compare-and-save; not a cross-process transaction."""
        with self._write_lock:
            existing = self.get(run.id)
            stage = next((s for s in existing.stages if s.stage_name == stage_name), None) if existing else None
            if (not existing or existing.review_revision != expected_revision or not stage
                    or stage.attempt_id != attempt_id or stage.status != StageStatus.RUNNING
                    or existing.status == ProductionRunStatus.CANCELLED):
                raise ValueError('STALE_STAGE_RESULT')
            return self._update_locked(run)

    def _update_locked(self, run: ProductionRun) -> ProductionRun:
        if not owns(run.organization_id):
            raise PermissionError('Run does not belong to the active organization')
        existing = self._stored(run.id)
        if current_scope() and existing and not owns(existing.organization_id):
            raise PermissionError('Existing run ownership cannot be changed')
        if existing and existing.review_revision > run.review_revision:
            raise ValueError('STALE_RUN_REVISION')
        run.updated_at = datetime.now(timezone.utc)
        self._persist(run)
        self._runs[run.id] = run.model_copy(deep=True)
        return run

    def clear_all(self) -> None:
        """Helper for clean testing environment."""
        if current_scope():
            raise PermissionError('Cannot clear all tenants from a scoped execution')
        self._runs.clear()
        for f in STORAGE_DIR.glob("*.json"):
            try:
                f.unlink()
            except Exception:
                pass


# Global accessor
run_repository: ProductionRunRepositoryInterface = DevelopmentRunRepository()
RunRepository = DevelopmentRunRepository

def get_run_repository() -> ProductionRunRepositoryInterface:
    return run_repository

