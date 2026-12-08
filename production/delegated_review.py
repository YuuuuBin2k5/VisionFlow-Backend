"""Evidence required for a channel policy to approve a rendered revision."""

from production.contracts import ProductionRun, ProductionRunStatus, QualityStatus
from production.review_policy import REQUIRED_AXES, approval_subject


def delegated_review_evidence(run: ProductionRun, input_rights: dict | None) -> dict | None:
    report = run.quality_report
    assets = run.resolved_assets
    if (run.status != ProductionRunStatus.HUMAN_REVIEW_PENDING or not report or report.run_id != run.id
            or report.overall_status != QualityStatus.PASS or run.blocker_count or report.blockers
            or report.blocker_count or report.warnings or run.human_review):
        return None
    if any(
        name not in report.evaluated_axes or not (axis := report.axes.get(name))
        or axis.status != QualityStatus.PASS or not axis.evidence or axis.blockers or axis.warnings
        for name in REQUIRED_AXES
    ):
        return None
    if not assets or not assets.resolutions or assets.rights_blocker_count:
        return None
    if not input_rights:
        return None
    audio = run.editor_plan.audio_track if run.editor_plan else None
    if not run.editor_plan or (audio and any(clip.type not in {"voice", "voiceover"} for clip in audio.clips)):
        return None
    return {
        "approval_subject_sha256": approval_subject(run), "quality_report_id": report.report_id,
        "review_revision": run.review_revision, "artifact_sha256": run.render_artifact.checksum_sha256,
    }
