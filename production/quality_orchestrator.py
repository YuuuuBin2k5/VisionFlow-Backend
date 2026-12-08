"""
Quality Orchestrator for VisionFlow Auto Production System (Phase 6 - Section 15, 16, 20, 21).
Executes the comprehensive post-render quality assurance pipeline across 6 axes:
Technical, Visual, Editorial, Content/Fact, Story, and Rights.
Coordinates bounded auto-fix retries and advances run state machine.
"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from production.contracts import (
    ProductionRun,
    ProductionRunStatus,
    QualityAxisReport,
    QualityReport,
    QualityStatus,
    RenderArtifact,
)
from production.quality.auto_fix import auto_fix
from production.quality.editorial_qc import editorial_qc
from production.quality.frame_semantic_qc import frame_semantic_qc
from production.quality.render_observations import observe_rendered_scenes
from production.quality.semantic_qc import semantic_qc
from production.quality.technical_qc import technical_qc
from production.render_handoff import render_handoff

logger = logging.getLogger("visionflow.production.quality_orchestrator")


class QualityOrchestrator:
    """
    Coordinates all quality gates, compiles 6-axis report, and triggers auto-fix if necessary.
    """

    def __init__(self):
        self.technical_evaluator = technical_qc
        self.semantic_evaluator = semantic_qc
        self.editorial_evaluator = editorial_qc
        self.frame_evaluator = frame_semantic_qc
        self.auto_fix_engine = auto_fix
        self.render_engine = render_handoff

    def run_post_render_qc(
        self,
        run: ProductionRun,
        artifact: RenderArtifact,
        attempt: int = 1,
        allow_auto_render: bool = True,
        defer_narration_review: bool = False,
    ) -> QualityReport:
        """
        Executes all active evaluators, verifies blocker gates, and updates run state.
        """
        run.status = ProductionRunStatus.QC_RUNNING

        # 1. Technical QC
        tech_axis = self.technical_evaluator.evaluate(artifact, run.editor_plan)

        # 2. Semantic (Visual & Content/Fact) QC
        visual_axis, content_axis = self.semantic_evaluator.evaluate(
            artifact=artifact,
            editor_plan=run.editor_plan,
            script_plan=run.script_plan,
            visual_plan=run.visual_plan,
            resolved_assets=run.resolved_assets,
            fact_pack=run.fact_pack,
        )

        # Pixel checks are distinct from semantic inspection. Missing evidence
        # must never inherit the metadata evaluator's PASS status.
        frame_details = {"status": "NOT_EVALUATED", "sampled": 0, "expected": 0}
        observations = None
        visual_review = None
        narration_review = None
        try:
            if not artifact.internal_file_path or not run.editor_plan:
                raise ValueError("Frame QC requires a local artifact and editor plan")
            video_path = Path(artifact.internal_file_path)
            if not video_path.is_file():
                raise ValueError("Frame QC artifact is unavailable")
            frame_report = self.frame_evaluator.evaluate(video_path, run.editor_plan)
            frame_details = {
                "status": "PASS" if frame_report.is_pass else "FAIL",
                "sampled": frame_report.total_frames_sampled,
                "expected": frame_report.expected_frames,
                "semantic_status": frame_report.semantic_status.value,
            }
            if not frame_report.is_pass:
                visual_axis.blockers.extend(frame_report.rejection_reasons)
                if not frame_report.rejection_reasons:
                    visual_axis.blockers.append("FRAME_QC_FAILED: frame checks did not pass.")
                visual_axis.status = QualityStatus.FAIL
                visual_axis.score = None
            else:
                visual_axis.status = QualityStatus.FAIL if visual_axis.blockers else frame_report.semantic_status
                visual_axis.score = None
                visual_axis.warnings.append("VISUAL_REVIEW_REQUIRED: Frame semantics have not been evaluated.")
            visual_axis.evidence.append(
                f"Pixel QC sampled {frame_report.total_frames_sampled}/{frame_report.expected_frames} frames."
            )
        except Exception:
            frame_details["status"] = "ERROR"
            visual_axis.status = QualityStatus.FAIL if visual_axis.blockers else QualityStatus.NOT_EVALUATED
            visual_axis.score = None
            visual_axis.warnings.append("FRAME_QC_UNAVAILABLE: Frame inspection requires review.")
        else:
            if run.request.overrides.get("editorial_schedule") and artifact.checksum_sha256:
                try:
                    observations = observe_rendered_scenes(video_path, run, artifact, frame_report, self.frame_evaluator.ffmpeg_bin)
                except Exception as exc:
                    logger.warning("Rendered scene observations unavailable (%s)", type(exc).__name__)
                if observations is not None and frame_report.is_pass:
                    from production.quality.render_semantic_review import inspect_rendered_visuals

                    try:
                        visual_review = inspect_rendered_visuals(run, artifact, observations, frame_report)
                    except Exception as exc:
                        logger.warning("Rendered visual assessment unavailable (%s)", type(exc).__name__)
                        visual_review = {"status": "NOT_EVALUATED", "reason": "ASSESSMENT_UNAVAILABLE"}
                if observations is not None and not defer_narration_review:
                    from production.quality.narration_alignment import inspect_narration

                    try:
                        narration_review = inspect_narration(video_path, run, artifact, observations)
                    except Exception as exc:
                        logger.warning("Narration alignment unavailable (%s)", type(exc).__name__)
                        narration_review = {"status": "NOT_EVALUATED", "reason": "LOCAL_TRANSCRIPTION_UNAVAILABLE"}

        # 3. Editorial QC
        edit_axis = self.editorial_evaluator.evaluate(artifact, run.editor_plan)

        # 4. Rights Axis (Evaluated in Phase 2/4, verified against blockers)
        rights_axis = self._evaluate_rights_axis(run)

        # 5. Story Axis (Evaluated from Phase 3 StoryPlan)
        story_axis = self._evaluate_story_axis(run)
        if observations is not None:
            with_audio = sum(scene["audio_coverage"] >= 0.95 for scene in observations["scenes"])
            story_axis.evidence.append(
                f"Measured audio coverage in {with_audio}/{len(observations['scenes'])} planned scene windows."
            )
            for scene in observations["scenes"]:
                if scene["audio_coverage"] >= 0.95 and scene["audible_fraction"] == 0:
                    edit_axis.warnings.append(f"SCENE_AUDIO_SILENT: Scene {scene['scene_index']} is silent in the render.")
            if edit_axis.warnings and edit_axis.status == QualityStatus.PASS:
                edit_axis.status = QualityStatus.WARN

        # Compile 6-axis map
        axes: Dict[str, QualityAxisReport] = {
            "technical": tech_axis,
            "visual": visual_axis,
            "content": content_axis,
            "edit": edit_axis,
            "rights": rights_axis,
            "story": story_axis,
        }

        # Collect blockers and warnings across all axes
        all_blockers: List[str] = []
        all_warnings: List[str] = []
        evaluated_axes_names: List[str] = []

        scores: List[float] = []
        incomplete_axes = []
        for ax_name, ax_rep in axes.items():
            all_blockers.extend(ax_rep.blockers)
            all_warnings.extend(ax_rep.warnings)
            if ax_rep.status in (QualityStatus.NOT_EVALUATED, QualityStatus.PENDING):
                incomplete_axes.append(ax_name)
            else:
                evaluated_axes_names.append(ax_name)
                if ax_rep.status == QualityStatus.FAIL and not ax_rep.blockers:
                    all_blockers.append(f"QC_AXIS_FAILED: {ax_name}")
                if ax_rep.score is not None:
                    scores.append(ax_rep.score)

        # Composite score calculation (Section 15, 16)
        composite_score = round(sum(scores) / len(scores), 3) if scores and not incomplete_axes else None

        # Determine overall status: Composite score CANNOT override blocker
        if all_blockers:
            overall_status = QualityStatus.FAIL
        elif incomplete_axes:
            overall_status = QualityStatus.NOT_EVALUATED
        elif all_warnings:
            overall_status = QualityStatus.WARN
        else:
            overall_status = QualityStatus.PASS

        # Pre-render timeline conformance score from editor plan
        drift_ms = run.editor_plan.timeline_drift_ms if run.editor_plan else 0.0
        conformance_score = max(0.0, round(1.0 - (drift_ms / 500.0), 3)) if drift_ms <= 100.0 else 0.70

        report = QualityReport(
            report_id=f"qc_{uuid.uuid4().hex[:8]}",
            run_id=run.id,
            stage_name="final_qc",
            overall_status=overall_status,
            score=composite_score,
            blocker_count=len(all_blockers),
            warning_count=len(all_warnings),
            content_score=content_axis.score,
            story_score=story_axis.score,
            visual_score=visual_axis.score,
            edit_score=edit_axis.score,
            timeline_conformance_score=conformance_score,
            technical_score=tech_axis.score,
            rights_score=rights_axis.score,
            evaluated_axes=evaluated_axes_names,
            axes=axes,
            warnings=all_warnings,
            blockers=all_blockers,
            evaluator_disclaimer="Structural and technical checks only; unevaluated axes require review. Scores do not predict engagement.",
            details={
                "incomplete_axes": incomplete_axes,
                "frame_qc": frame_details,
                **({"render_observations": observations} if observations is not None else {}),
                **({"render_visual_review": visual_review} if visual_review is not None else {}),
                **({"narration_alignment": narration_review} if narration_review is not None else {}),
                "attempt": attempt,
                "duration_seconds": artifact.duration_seconds,
                "file_size_bytes": artifact.file_size_bytes,
                "video_codec": artifact.video_codec,
                "audio_codec": artifact.audio_codec,
            },
        )

        run.quality_report = report
        run.quality_score = composite_score
        run.blocker_count = len(all_blockers)

        # Track first-pass QC pass
        if run.first_pass_qc_pass is None and attempt == 1:
            run.first_pass_qc_pass = (
                overall_status in (QualityStatus.PASS, QualityStatus.WARN)
                and len(all_blockers) == 0 and not incomplete_axes
            )

        # Decision & State Transition (Section 20, 21)
        if overall_status in (QualityStatus.PASS, QualityStatus.WARN) and len(all_blockers) == 0 and not incomplete_axes:
            run.status = ProductionRunStatus.READY
            logger.info("Quality Orchestrator: Run %s passed all gates -> READY", run.id)
            return report

        # Auto-Fix Evaluation
        if all_blockers and allow_auto_render and self.auto_fix_engine.can_auto_fix(report, attempt):
            run.status = ProductionRunStatus.QC_RETRY
            logger.info("Quality Orchestrator: Attempting auto-fix (attempt %d) for run %s", attempt, run.id)
            ok, fix_desc, affected_stages = self.auto_fix_engine.attempt_auto_fix(run, report, attempt)
            if ok:
                # Re-render affected artifact
                try:
                    new_artifact = self.render_engine.render(run.editor_plan, run_id=run.id)
                    run.render_artifact = new_artifact
                    # Recursive evaluation of fixed artifact
                    return self.run_post_render_qc(run, new_artifact, attempt=attempt + 1)
                except Exception as render_err:
                    logger.error("Auto-fix re-render failed: %s", render_err)
                    run.status = ProductionRunStatus.RENDER_FAILED
                    run.error_message = f"Auto-fix re-render failed: {render_err}"
                    return report

        # If unfixable or max attempts exceeded
        if any("rights" in b.lower() for b in all_blockers):
            run.status = ProductionRunStatus.BLOCKED_RIGHTS
        elif any("claim" in b.lower() or "fact" in b.lower() for b in all_blockers):
            run.status = ProductionRunStatus.BLOCKED_FACTS
        else:
            run.status = ProductionRunStatus.NEEDS_REVIEW

        logger.warning(
            "Quality Orchestrator: Run %s did not pass gates -> %s (%d blockers)",
            run.id,
            run.status,
            len(all_blockers),
        )
        return report

    def _evaluate_rights_axis(self, run: ProductionRun) -> QualityAxisReport:
        if run.resolved_assets and run.resolved_assets.rights_blocker_count > 0:
            return QualityAxisReport(
                status=QualityStatus.FAIL,
                score=0.0,
                blockers=[f"Asset resolution reported {run.resolved_assets.rights_blocker_count} rights blocker(s)."],
            )
        if not run.resolved_assets or not run.resolved_assets.resolutions:
            return QualityAxisReport(
                status=QualityStatus.NOT_EVALUATED,
                warnings=["RIGHTS_REVIEW_REQUIRED: No resolved asset evidence available."],
            )
        evidence = ["Rights status checked against recorded asset metadata; not an independent license audit."]
        blockers = []
        incomplete = False
        selected = run.resolved_assets.selected_assets
        for asset in selected:
            rights = asset.rights_state.value
            if rights in {"BLOCKED", "RESTRICTED"}:
                blockers.append(f"Asset '{asset.asset_id}' has blocked rights status: {rights}")
            elif rights not in {"OWNED", "LICENSED_COMMERCIAL", "PERMISSION_COMMERCIAL", "APPROVED_STOCK"}:
                incomplete = True
        incomplete = incomplete or len(selected) != len(run.resolved_assets.resolutions)

        status = QualityStatus.FAIL if blockers else QualityStatus.NOT_EVALUATED if incomplete else QualityStatus.PASS
        score = 0.0 if blockers else None if incomplete else 1.0
        return QualityAxisReport(
            status=status,
            score=score,
            evidence=evidence,
            blockers=blockers,
            warnings=["RIGHTS_REVIEW_REQUIRED: Selected asset rights are incomplete."] if incomplete else [],
        )

    def _evaluate_story_axis(self, run: ProductionRun) -> QualityAxisReport:
        if not run.story_plan:
            return QualityAxisReport(status=QualityStatus.NOT_EVALUATED, score=None)

        evidence = [f"Story Archetype: {run.story_plan.archetype.value} with {len(run.story_plan.beats)} narrative beats."]
        return QualityAxisReport(
            status=QualityStatus.NOT_EVALUATED,
            score=None,
            evidence=evidence,
            blockers=[],
            warnings=["STORY_REVIEW_REQUIRED: Plan structure does not establish editorial quality."],
        )


# Singleton instance
quality_orchestrator = QualityOrchestrator()
