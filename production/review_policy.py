"""Shared approval invariants; no I/O, provider calls or implicit overrides."""
import hashlib
import json
import re

from production.contracts import ProductionRun, QualityStatus, ReviewSource

REQUIRED_AXES = ('technical', 'visual', 'content', 'edit', 'rights', 'story')


def approval_subject(run: ProductionRun) -> str:
    artifact = run.render_artifact
    if not artifact or artifact.run_id != run.id or artifact.duration_seconds <= 0:
        raise ValueError('APPROVAL_ARTIFACT_REQUIRED: A rendered artifact for this run is required')
    if not artifact.checksum_sha256 or not re.fullmatch(r'[a-fA-F0-9]{64}', artifact.checksum_sha256):
        raise ValueError('APPROVAL_CHECKSUM_REQUIRED: Re-render or verify artifact bytes before approval')
    payload = {
        'run_id': run.id, 'review_revision': run.review_revision,
        'artifact_sha256': artifact.checksum_sha256.lower(),
        'quality_report_id': run.quality_report.report_id if run.quality_report else None,
        'script': run.script_plan.model_dump(mode='json') if run.script_plan else None,
        'editor': run.editor_plan.model_dump(mode='json') if run.editor_plan else None,
        'facts': run.fact_pack.model_dump(mode='json') if run.fact_pack else None,
        'visual': run.visual_plan.model_dump(mode='json') if run.visual_plan else None,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def incomplete_review_axes(run: ProductionRun) -> list[str]:
    report = run.quality_report
    if not report or report.run_id != run.id:
        raise ValueError('APPROVAL_QC_REQUIRED: A quality report for this run is required')
    if run.blocker_count or report.blocker_count or report.blockers or report.overall_status == QualityStatus.FAIL:
        raise ValueError('APPROVAL_QC_BLOCKED: Resolve QC blockers before approval')
    if any(axis.blockers or axis.status == QualityStatus.FAIL for axis in report.axes.values()):
        raise ValueError('APPROVAL_QC_BLOCKED: An axis has unresolved blockers')
    technical = report.axes.get('technical')
    if not technical or technical.status not in (QualityStatus.PASS, QualityStatus.WARN):
        raise ValueError('APPROVAL_TECHNICAL_REQUIRED: Technical inspection must complete before approval')
    missing = [name for name in REQUIRED_AXES if name not in report.axes or report.axes[name].status in (
        QualityStatus.NOT_EVALUATED, QualityStatus.PENDING)]
    if report.overall_status in (QualityStatus.NOT_EVALUATED, QualityStatus.PENDING) and not missing:
        missing.append('overall')
    return missing


def require_current_operator_approval(run: ProductionRun) -> None:
    incomplete_review_axes(run)
    review = run.human_review
    if not review or review.decision != 'APPROVED' or not review.approved_at:
        raise ValueError('OPERATOR_APPROVAL_REQUIRED: An explicit operator review is required')
    if review.review_source != ReviewSource.REAL_OPERATOR or not review.is_operator_review or not review.reviewer.strip():
        raise ValueError('OPERATOR_APPROVAL_REQUIRED: Simulated reviews cannot authorize publication')
    if review.run_id != run.id or review.subject_sha256 != approval_subject(run):
        raise ValueError('STALE_APPROVAL: Content or artifact changed; review the current version again')
    missing = incomplete_review_axes(run)
    if missing and (not review.notes or not review.notes.strip() or not set(missing).issubset(review.acknowledged_incomplete_axes)):
        raise ValueError('INCOMPLETE_REVIEW_REQUIRED: Acknowledge incomplete checks before publication')
