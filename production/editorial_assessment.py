"""Operator evidence for editorial QC on an immutable rendered revision."""

from datetime import UTC, datetime
from typing import Annotated, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field

from production.contracts import ProductionRunStatus, QualityStatus
from production.remote_manifest import Checksum

Observation = Annotated[str, Field(min_length=12, max_length=1000)]


class SceneAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    scene_index: int = Field(ge=1)
    visual_observation: Observation
    visual_matches: bool


class EditorialAssessmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    expected_revision: int = Field(ge=0)
    expected_artifact_sha256: Checksum
    expected_quality_report_id: str = Field(min_length=1, max_length=128)
    story_observation: Observation
    story_delivers: bool
    factual_basis: Literal["SOURCE_REVIEWED", "NO_FACTUAL_CLAIMS"]
    factual_observation: Observation
    factual_review_complete: bool
    scenes: list[SceneAssessment] = Field(min_length=1, max_length=100)


def record_editorial_assessment(run, command: EditorialAssessmentRequest, reviewer: str) -> None:
    report = run.quality_report
    artifact = run.render_artifact
    if (not report or report.run_id != run.id or not artifact or artifact.run_id != run.id
            or command.expected_revision != run.review_revision or command.expected_artifact_sha256 != artifact.checksum_sha256
            or command.expected_quality_report_id != report.report_id):
        raise ValueError("STALE_EDITORIAL_ASSESSMENT")
    if run.status not in {ProductionRunStatus.HUMAN_REVIEW_PENDING, ProductionRunStatus.NEEDS_REVIEW} or run.human_review:
        raise ValueError("EDITORIAL_ASSESSMENT_UNAVAILABLE")
    if report.details.get("editorial_assessment"):
        raise ValueError("EDITORIAL_ASSESSMENT_ALREADY_RECORDED")
    measured = report.details.get("render_observations") or {}
    if (measured.get("artifact_sha256") != artifact.checksum_sha256
            or measured.get("review_revision") != run.review_revision):
        raise ValueError("RENDER_OBSERVATIONS_REQUIRED")
    if command.factual_basis == "NO_FACTUAL_CLAIMS" and (
        (run.fact_pack and run.fact_pack.claims) or
        (run.script_plan and any(scene.fact_refs for scene in run.script_plan.scenes))
    ):
        raise ValueError("FACTUAL_SOURCE_REVIEW_REQUIRED")
    scenes = measured["scenes"]
    by_scene = {scene.scene_index: scene for scene in command.scenes}
    expected = {scene["scene_index"] for scene in scenes}
    if (len(expected) != len(scenes) or len(by_scene) != len(command.scenes) or set(by_scene) != expected
            or any(len(scene["frames"]) != 3 for scene in scenes)):
        raise ValueError("EDITORIAL_SCENE_COVERAGE_REQUIRED")
    # Keep technical blockers and earlier findings. Replace only the warnings
    # that explicitly asked for this assessment.
    assessments = {
        "visual": (all(scene.visual_matches for scene in command.scenes),
                   [f"Scene {scene.scene_index}: {scene.visual_observation}" for scene in command.scenes],
                   ("VISUAL_REVIEW_REQUIRED:",)),
        "story": (command.story_delivers, [command.story_observation], ("STORY_REVIEW_REQUIRED:",)),
        "content": (command.factual_review_complete, [f"{command.factual_basis}: {command.factual_observation}"],
                    ("FACTUAL_REVIEW_REQUIRED:", "CONTENT_REVIEW_REQUIRED:")),
    }
    if not set(assessments).issubset(report.axes):
        raise ValueError("EDITORIAL_AXES_REQUIRED")
    prior_blockers = list(report.blockers)
    prior_warnings = [warning for warning in report.warnings if not warning.startswith(
        tuple(prompt for _, _, prompts in assessments.values() for prompt in prompts)
    )]
    for name, (accepted, findings, prompts) in assessments.items():
        axis = report.axes[name]
        axis.evidence.extend(findings)
        axis.warnings = [warning for warning in axis.warnings if not warning.startswith(prompts)]
        if not accepted:
            axis.blockers.append(f"EDITORIAL_REVIEW_FAILED: {name}")
        axis.status = QualityStatus.FAIL if axis.blockers or axis.status == QualityStatus.FAIL else (
            QualityStatus.WARN if axis.warnings else QualityStatus.PASS
        )
        axis.score = None
    report.details["editorial_assessment"] = {
        **command.model_dump(mode="json"), "reviewed_by": reviewer, "recorded_at": datetime.now(UTC).isoformat(),
    }
    report.evaluated_axes = [name for name, axis in report.axes.items()
                             if axis.status not in {QualityStatus.NOT_EVALUATED, QualityStatus.PENDING}]
    incomplete = [name for name in report.axes if name not in report.evaluated_axes]
    report.details["incomplete_axes"] = incomplete
    report.warnings = list(dict.fromkeys([*prior_warnings, *(warning for axis in report.axes.values() for warning in axis.warnings)]))
    report.blockers = list(dict.fromkeys([*prior_blockers, *(blocker for axis in report.axes.values() for blocker in axis.blockers)]))
    for name, axis in report.axes.items():
        if axis.status == QualityStatus.FAIL and not axis.blockers:
            report.blockers.append(f"QC_AXIS_FAILED: {name}")
    report.blocker_count, report.warning_count = len(report.blockers), len(report.warnings)
    report.overall_status = (
        QualityStatus.FAIL if report.blockers else QualityStatus.NOT_EVALUATED if incomplete else
        QualityStatus.WARN if report.warnings else QualityStatus.PASS
    )
    report.score = report.story_score = report.visual_score = report.content_score = None
    report.report_id = f"qc_{uuid.uuid4().hex[:8]}"
    report.evaluator_disclaimer = "Measured render checks and operator observations. Audience outcomes were not measured."
    run.blocker_count = report.blocker_count
    run.quality_score = None
    run.status = (ProductionRunStatus.HUMAN_REVIEW_PENDING if report.overall_status == QualityStatus.PASS
                  else ProductionRunStatus.NEEDS_REVIEW)
