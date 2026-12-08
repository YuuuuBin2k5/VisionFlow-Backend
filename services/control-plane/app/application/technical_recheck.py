"""Retry deterministic technical checks on a previously accepted remote export."""

from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import uuid

from pydantic import BaseModel, ConfigDict, Field
from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import text

from production.artifact_storage import get_artifact_storage
from production.contracts import ProductionRunStatus, QualityStatus
from production.quality.technical_qc import technical_qc
from production.remote_manifest import Checksum, sha256_file
from production.remote_render import load_remote_run
from production.review_actions import edit_run
from production.tenant_scope import actor


@contextmanager
def _technical_recheck_slot():
    from app.infrastructure.database import get_engine

    # A session lock survives commit but disappears if the database connection dies.
    key = {"key": "visionflow:technical-recheck:v1"}
    with get_engine().connect() as connection:
        try:
            acquired = connection.scalar(text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))"), key)
            connection.commit()
        except BaseException:
            connection.invalidate()
            raise
        if not acquired:
            raise ValueError("TECHNICAL_RECHECK_BUSY")
        try:
            yield
        finally:
            try:
                if not connection.scalar(text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))"), key):
                    connection.invalidate()
                else:
                    connection.commit()
            except BaseException:
                connection.invalidate()
                raise


class TechnicalRecheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=0)
    expected_artifact_sha256: Checksum
    expected_quality_report_id: str = Field(min_length=1, max_length=128)


def _require_current(run, command: TechnicalRecheckRequest):
    if run is None or not run.render_artifact or not run.quality_report:
        raise ValueError("REMOTE_EXPORT_REQUIRED")
    artifact, report = run.render_artifact, run.quality_report
    if (run.review_revision != command.expected_revision or artifact.checksum_sha256 != command.expected_artifact_sha256
            or report.report_id != command.expected_quality_report_id):
        raise ValueError("STALE_TECHNICAL_RECHECK")
    axis = report.axes.get("technical")
    if (run.status != ProductionRunStatus.NEEDS_REVIEW or run.human_review or not artifact.storage_ref
            or not axis or axis.status != QualityStatus.NOT_EVALUATED or axis.blockers):
        raise ValueError("TECHNICAL_RECHECK_UNAVAILABLE")
    return artifact, report, axis


def recheck_remote_technical_quality(run_id: str, command: TechnicalRecheckRequest):
    with _technical_recheck_slot():
        _recheck_current_export(run_id, command)


def _recheck_current_export(run_id: str, command: TechnicalRecheckRequest):
    snapshot = load_remote_run(run_id)
    receipt = snapshot.quality_report.details.get("technical_recheck", {}) if snapshot and snapshot.quality_report else {}
    if (snapshot and snapshot.render_artifact and snapshot.quality_report
            and snapshot.status != ProductionRunStatus.CANCELLED
            and snapshot.review_revision == command.expected_revision
            and snapshot.render_artifact.checksum_sha256 == command.expected_artifact_sha256
            and receipt.get("previous_report_id") == command.expected_quality_report_id
            and receipt.get("result_report_id") == snapshot.quality_report.report_id):
        return  # The previous response was lost after the report committed.
    artifact, _, _ = _require_current(snapshot, command)
    with TemporaryDirectory(prefix="vf-technical-qc-") as directory:
        path = Path(directory) / "final.mp4"
        try:
            get_artifact_storage().download_to(artifact.storage_ref, path)
        except (BotoCoreError, ClientError) as exc:
            raise OSError("Accepted artifact could not be retrieved") from exc
        if path.stat().st_size != artifact.file_size_bytes or sha256_file(path) != artifact.checksum_sha256:
            raise ValueError("OUTPUT_CHECKSUM_MISMATCH")
        measured = technical_qc.evaluate(artifact.model_copy(update={"internal_file_path": str(path)}),
                                         snapshot.editor_plan)

    with edit_run(run_id, require_remote=True, replace_quality_report_id=command.expected_quality_report_id) as run:
        current_artifact, report, previous = _require_current(run, command)
        if current_artifact.storage_ref != artifact.storage_ref:
            raise ValueError("STALE_TECHNICAL_RECHECK")
        report.axes["technical"] = measured
        retained = [warning for warning in report.warnings if warning not in previous.warnings]
        report.warnings = list(dict.fromkeys([*retained, *(w for axis in report.axes.values() for w in axis.warnings)]))
        axis_blockers = [blocker for axis in report.axes.values() for blocker in axis.blockers]
        failed_axes = [f"QC_AXIS_FAILED: {name}" for name, axis in report.axes.items()
                       if axis.status == QualityStatus.FAIL and not axis.blockers]
        report.blockers = list(dict.fromkeys([*report.blockers, *axis_blockers, *failed_axes]))
        report.evaluated_axes = [name for name, axis in report.axes.items()
                                 if axis.status not in {QualityStatus.PENDING, QualityStatus.NOT_EVALUATED}]
        missing = [name for name in report.axes if name not in report.evaluated_axes]
        report.details["incomplete_axes"] = missing
        new_report_id = f"qc_{uuid.uuid4().hex[:8]}"
        report.details["technical_recheck"] = {
            "previous_report_id": report.report_id, "result_report_id": new_report_id,
            "actor": actor(), "recorded_at": datetime.now(UTC).isoformat(),
        }
        report.report_id = new_report_id
        report.warning_count, report.blocker_count = len(report.warnings), len(report.blockers)
        report.technical_score = measured.score
        report.overall_status = (
            QualityStatus.FAIL if report.blockers else QualityStatus.NOT_EVALUATED if missing else
            QualityStatus.WARN if report.warnings else QualityStatus.PASS
        )
        scores = [axis.score for axis in report.axes.values() if axis.score is not None]
        report.score = round(sum(scores) / len(scores), 3) if scores and not missing else None
        run.quality_score, run.blocker_count = report.score, report.blocker_count
        if report.overall_status in {QualityStatus.PASS, QualityStatus.WARN}:
            run.status = ProductionRunStatus.HUMAN_REVIEW_PENDING
        run.updated_at = datetime.now(UTC)
