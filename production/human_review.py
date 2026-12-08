"""
Real Human Review Workflow & Dataset Storage for VisionFlow (Phase 7 - Section 6 & 7).
Enforces the mandatory operator review gate (READY -> HUMAN_REVIEW_PENDING -> APPROVED / CHANGES_REQUESTED).
Ensures human ratings are authentic operator actions, completely isolated from AI-generated metrics.
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from production.contracts import (
    HumanReviewRatings,
    HumanReviewRecord,
    ReviewSource,
    ProductionRun,
    ProductionRunStatus,
    PublicationStatus,
    SceneFeedbackItem,
)
from production.repositories.run_repository import run_repository
from production.review_policy import approval_subject, incomplete_review_axes

logger = logging.getLogger("visionflow.production.human_review")

REVIEWS_DIR = Path(os.getenv("VISIONFLOW_REVIEWS_DIR", ".reviews_storage")).resolve()
REVIEWS_DIR.mkdir(parents=True, exist_ok=True)


class HumanReviewError(RuntimeError):
    """Raised when human review submission fails validation."""


class HumanReviewService:
    """
    Manages operator review lifecycle and fine-tuning dataset persistence.
    """

    def __init__(self, storage_dir: Optional[Path] = None):
        self.storage_dir = storage_dir or REVIEWS_DIR
        self.storage_dir.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _review_run(self, run_id):
        from production.remote_render import remote_render_enabled
        state = {"changed": True}
        if remote_render_enabled():
            from production.review_actions import SkipRunEdit, edit_run
            try:
                with edit_run(run_id, require_remote=True, synchronize_review=True) as run:
                    yield run, state
                    if not state["changed"]:
                        raise SkipRunEdit()
            except (ValueError, PermissionError) as exc:
                raise HumanReviewError(str(exc)) from exc
            if not state["changed"]:
                return
            # PostgreSQL is authoritative. A failed optional archive cannot undo
            # a committed decision or make a retry approve another revision.
            try:
                self._persist_review(run.human_review)
            except OSError:
                logger.warning('Review archive unavailable for run %s; decision remains durable', run_id)
        else:
            with getattr(run_repository, '_write_lock', nullcontext()):
                run = run_repository.get(run_id)
                if not run:
                    raise HumanReviewError(f'Production run not found: {run_id}')
                run = run.model_copy(deep=True)
                yield run, state
                if not state["changed"]:
                    return
                self._persist_review(run.human_review)
                run_repository.update(run)

    def submit_review(
        self,
        run_id: str,
        reviewer: str,
        ratings: Optional[HumanReviewRatings] = None,
        decision: str = "APPROVED",  # "APPROVED" or "CHANGES_REQUESTED"
        notes: Optional[str] = None,
        changed_scenes: Optional[List[int]] = None,
        scene_feedback: Optional[Dict[int, SceneFeedbackItem]] = None,
        review_source: ReviewSource = ReviewSource.REAL_OPERATOR,
        client_source: Optional[str] = None,
        session_id: Optional[str] = None,
        expected_revision: Optional[int] = None,
        expected_artifact_sha256: Optional[str] = None,
    ) -> HumanReviewRecord:
        """
        Processes human operator review.
        Enforces that ratings originate exclusively from operator input.
        """
        if not reviewer or not reviewer.strip():
            raise HumanReviewError("Reviewer identity is required for audit trail")

        if decision not in ("APPROVED", "CHANGES_REQUESTED"):
            raise HumanReviewError(f"Invalid review decision: {decision}. Must be APPROVED or CHANGES_REQUESTED")

        with self._review_run(run_id) as (run, tx_state):
            # Enforce expected revision/checksum before state checks so stale tabs
            # always receive STALE_REVIEW instead of a misleading status error or
            # accidental idempotent match against a newer video.
            if expected_revision is not None and expected_revision != run.review_revision:
                raise HumanReviewError("STALE_REVIEW: Revision changed; refresh before reviewing")
            if expected_artifact_sha256 is not None:
                actual_sha = (run.render_artifact.checksum_sha256 or "").lower() if run.render_artifact else ""
                if not actual_sha or expected_artifact_sha256.strip().lower() != actual_sha:
                    raise HumanReviewError("STALE_REVIEW: Artifact changed; refresh before reviewing")

            real_approval = decision == "APPROVED" and review_source == ReviewSource.REAL_OPERATOR

            # Idempotent retry for an already committed operator approval of the exact
            # same revision, artifact checksum, and approval subject (e.g. lost HTTP response).
            if real_approval and run.status == ProductionRunStatus.APPROVED:
                try:
                    current_subject = approval_subject(run)
                except ValueError as exc:
                    raise HumanReviewError(str(exc)) from exc
                existing = run.human_review
                if (
                    existing is not None
                    and existing.decision == "APPROVED"
                    and existing.is_operator_review
                    and existing.review_source == ReviewSource.REAL_OPERATOR
                    and existing.approved_at is not None
                    and existing.review_revision == run.review_revision
                    and (existing.artifact_sha256 or "").lower() == (run.render_artifact.checksum_sha256 or "").lower()
                    and existing.subject_sha256 == current_subject
                ):
                    tx_state["changed"] = False
                    return existing
                raise HumanReviewError("STALE_APPROVAL: Content or artifact changed after approval; refresh before reviewing")

            # Idempotent retry for an identical CHANGES_REQUESTED on the same revision/notes.
            if (
                decision == "CHANGES_REQUESTED"
                and review_source == ReviewSource.REAL_OPERATOR
                and run.status == ProductionRunStatus.CHANGES_REQUESTED
                and run.human_review is not None
                and run.human_review.decision == "CHANGES_REQUESTED"
                and run.human_review.is_operator_review
                and run.human_review.review_revision == run.review_revision
                and run.human_review.reviewer == reviewer.strip()
                and (run.human_review.notes or "").strip() == (notes or "").strip()
            ):
                tx_state["changed"] = False
                return run.human_review

            # Check that video reached READY or HUMAN_REVIEW_PENDING before approval
            allowed_prior_states = {
                ProductionRunStatus.READY,
                ProductionRunStatus.HUMAN_REVIEW_PENDING,
                ProductionRunStatus.CHANGES_REQUESTED,
                ProductionRunStatus.NEEDS_REVIEW,
            }
            if run.status not in allowed_prior_states:
                raise HumanReviewError(f"Run {run_id} is in status {run.status}, cannot be approved prior to READY/REVIEW")

            subject = None
            incomplete = []
            if real_approval:
                try:
                    subject = approval_subject(run)
                    incomplete = incomplete_review_axes(run)
                except ValueError as exc:
                    raise HumanReviewError(str(exc)) from exc
                if incomplete and not (notes and notes.strip()):
                    raise HumanReviewError("Review notes are required to acknowledge incomplete checks: " + ", ".join(incomplete))

            now = datetime.now(timezone.utc)
            record = HumanReviewRecord(
                run_id=run_id,
                reviewer=reviewer.strip(),
                reviewer_id=reviewer.strip(),
                review_source=review_source,
                submitted_at=now,
                client_source=client_source,
                session_id=session_id,
                subject_sha256=subject,
                artifact_sha256=run.render_artifact.checksum_sha256 if subject else None,
                review_revision=run.review_revision,
                quality_report_id=run.quality_report.report_id if run.quality_report else None,
                acknowledged_incomplete_axes=incomplete,
                ratings=ratings,
                decision=decision,
                notes=notes,
                changed_scenes=changed_scenes or [],
                scene_feedback=scene_feedback or {},
                is_operator_review=review_source == ReviewSource.REAL_OPERATOR,
                approved_at=now if real_approval else None,
                created_at=now,
            )

            # First-pass human approval tracking (attempt 1 without changes requested or manual intervention)
            if review_source == ReviewSource.REAL_OPERATOR and run.first_pass_human_approval is None:
                run.first_pass_human_approval = (
                    decision == "APPROVED"
                    and len(run.auto_fix_history) == 0
                    and len(run.manual_interventions) == 0
                )

            # Update run status
            if real_approval:
                run.status = ProductionRunStatus.APPROVED
                run.publication_status = PublicationStatus.APPROVED
            elif decision == "CHANGES_REQUESTED" and review_source == ReviewSource.REAL_OPERATOR:
                run.status = ProductionRunStatus.CHANGES_REQUESTED

            run.human_review = record
        logger.info("Recorded %s review for run %s by %s (Decision: %s)", review_source.value, run_id, reviewer, decision)
        return record

    def _persist_review(self, record: HumanReviewRecord) -> None:
        file_path = self.storage_dir / f"{record.run_id}_{record.review_id}.json"
        tmp_path = file_path.with_suffix(".tmp")
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(record.model_dump_json(indent=2))
        import os
        os.replace(tmp_path, file_path)

    def get_review(self, run_id: str) -> Optional[HumanReviewRecord]:
        from production.remote_render import remote_render_enabled, load_remote_run
        if remote_render_enabled():
            remote = load_remote_run(run_id)
            # An invalidated/absent approval must not be resurrected from an
            # historical archive (including an archive of a failed transaction).
            return remote.human_review if remote else None
        run = run_repository.get(run_id)
        from production.tenant_scope import current_scope
        if current_scope() and run is None:
            return None
        if run:
            return run.human_review

        # Check storage disk
        for f in self.storage_dir.glob(f"{run_id}_*.json"):
            try:
                with open(f, "r", encoding="utf-8") as fp:
                    return HumanReviewRecord.model_validate(json.load(fp))
            except Exception:
                pass
        return None

    def export_dataset(self) -> List[Dict[str, Any]]:
        """
        Exports all persisted human review records for model training and ranking calibration.
        """
        dataset = []
        for f in self.storage_dir.glob("*.json"):
            try:
                with open(f, "r", encoding="utf-8") as fp:
                    data = json.load(fp)
                from production.tenant_scope import current_scope
                if current_scope() is None or run_repository.get(data.get('run_id', '')):
                    dataset.append(data)
            except Exception:
                pass
        return dataset


human_review_service = HumanReviewService()
