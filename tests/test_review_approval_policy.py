"""Authorization of publication requires a review of the current artifact."""
import hashlib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from production.contracts import (
    AutoVideoRequest, ProductionRun, ProductionRunStatus, QualityAxisReport,
    QualityReport, QualityStatus, RenderArtifact, ReviewSource, ScriptPlan,
)
from production.human_review import HumanReviewError, HumanReviewService
from production.publishing_bridge import PublicationRequest, PublishingBridge, PublishingSafetyError
from production.review_policy import REQUIRED_AXES


@pytest.fixture
def review_case(tmp_path, monkeypatch):
    import production.human_review as reviews
    import production.publishing_bridge as publishing
    path = tmp_path / 'artifact.mp4'
    path.write_bytes(b'unit fixture bytes, no real rendering claimed')
    run = ProductionRun(id='review-test', request=AutoVideoRequest(request_id='test', instruction='test'),
        status=ProductionRunStatus.NEEDS_REVIEW,
        render_artifact=RenderArtifact(run_id='review-test', output_path_ref='artifact.mp4',
            internal_file_path=str(path), duration_seconds=5,
            checksum_sha256=hashlib.sha256(path.read_bytes()).hexdigest()),
        quality_report=QualityReport(report_id='qc-test', run_id='review-test', stage_name='final_qc',
            overall_status=QualityStatus.NOT_EVALUATED,
            axes={'technical': QualityAxisReport(status=QualityStatus.PASS)}))
    store = {'run': run}
    repo = SimpleNamespace(get=lambda _: store['run'], update=lambda value: store.update(run=value))
    monkeypatch.setattr(reviews, 'run_repository', repo)
    monkeypatch.setattr(publishing, 'run_repository', repo)
    return store, HumanReviewService(tmp_path / 'reviews'), PublishingBridge(), path


def approve(store, service, **kwargs):
    return service.submit_review(store['run'].id, 'editor', notes='Reviewed missing semantic and editorial checks manually', **kwargs)


def publish(store, bridge, **kwargs):
    return bridge.request_publication(PublicationRequest(run_id=store['run'].id, platform='youtube', channel_id='channel',
        title='test', description='test', **kwargs))


def test_manual_review_acknowledges_incomplete_checks_without_faking_qc(review_case):
    store, service, bridge, _ = review_case
    record = approve(store, service)
    assert record.subject_sha256
    assert record.artifact_sha256 == store['run'].render_artifact.checksum_sha256
    assert record.acknowledged_incomplete_axes == [name for name in REQUIRED_AXES if name != 'technical']
    assert store['run'].quality_report.overall_status == QualityStatus.NOT_EVALUATED
    assert store['run'].status == ProductionRunStatus.APPROVED
    result = publish(store, bridge)
    assert not result.provider_confirmed
    assert result.external_post_id is None


@pytest.mark.parametrize('defect', ['no_artifact', 'no_checksum', 'no_report', 'wrong_run', 'technical_missing', 'axis_failure', 'blocker'])
def test_cannot_approve_missing_or_failed_evidence(review_case, defect):
    store, service, _, _ = review_case
    run = store['run']
    if defect == 'no_artifact': run.render_artifact = None
    elif defect == 'no_checksum': run.render_artifact.checksum_sha256 = None
    elif defect == 'no_report': run.quality_report = None
    elif defect == 'wrong_run': run.quality_report.run_id = 'another-run'
    elif defect == 'technical_missing': run.quality_report.axes = {}
    elif defect == 'axis_failure': run.quality_report.axes['visual'] = QualityAxisReport(status=QualityStatus.FAIL)
    else: run.quality_report.blockers = ['Known defect']
    with pytest.raises(HumanReviewError): approve(store, service)
    assert store['run'].status == ProductionRunStatus.NEEDS_REVIEW
    assert store['run'].human_review is None


def test_incomplete_checks_need_explicit_review_notes(review_case):
    store, service, _, _ = review_case
    with pytest.raises(HumanReviewError, match='notes are required'):
        service.submit_review(store['run'].id, 'editor', notes=' ')


@pytest.mark.parametrize('change', ['revision', 'artifact', 'script', 'qc', 'bytes'])
def test_changed_subject_cannot_reuse_approval(review_case, change):
    store, service, bridge, path = review_case
    approve(store, service)
    run = store['run']
    if change == 'revision': run.review_revision += 1
    elif change == 'artifact': run.render_artifact.checksum_sha256 = 'b' * 64
    elif change == 'script': run.script_plan = ScriptPlan(title='changed', full_script='new content')
    elif change == 'qc': run.quality_report.report_id = 'new-qc'
    else: path.write_bytes(b'changed after approval')
    with pytest.raises(PublishingSafetyError, match='STALE_APPROVAL|ARTIFACT_CHANGED'):
        publish(store, bridge)


def test_simulated_review_does_not_authorize_publication(review_case):
    store, service, bridge, _ = review_case
    record = approve(store, service, review_source=ReviewSource.SIMULATED_OPERATOR)
    assert record.approved_at is None
    assert record.subject_sha256 is None
    assert store['run'].status == ProductionRunStatus.NEEDS_REVIEW
    with pytest.raises(PublishingSafetyError): publish(store, bridge)


def test_status_and_override_are_not_approval_evidence(review_case):
    store, _, bridge, _ = review_case
    store['run'].status = ProductionRunStatus.APPROVED
    with pytest.raises(PublishingSafetyError, match='OPERATOR_APPROVAL_REQUIRED'): publish(store, bridge)
    with pytest.raises(PublishingSafetyError, match='override is unsupported'): publish(store, bridge, override_auto_publish=True)


def test_persistence_failure_does_not_mutate_authoritative_run(review_case, monkeypatch):
    store, service, _, _ = review_case
    monkeypatch.setattr(service, '_persist_review', Mock(side_effect=OSError('disk full')))
    with pytest.raises(OSError): approve(store, service)
    assert store['run'].status == ProductionRunStatus.NEEDS_REVIEW
    assert store['run'].human_review is None


@pytest.mark.parametrize('field,value', [('expected_revision', 99), ('expected_artifact_sha256', 'b' * 64)])
def test_stale_client_cannot_approve_new_server_version(review_case, field, value):
    store, service, _, _ = review_case
    with pytest.raises(HumanReviewError, match='STALE_REVIEW'): approve(store, service, **{field: value})


def test_retried_approval_for_same_revision_and_checksum_is_idempotent(review_case):
    store, service, _, _ = review_case
    run = store['run']
    sha = run.render_artifact.checksum_sha256
    first = approve(store, service, expected_revision=run.review_revision, expected_artifact_sha256=sha)
    archive_files_before = sorted(service.storage_dir.glob('*.json'))

    replayed = approve(store, service, expected_revision=run.review_revision, expected_artifact_sha256=sha.upper())
    assert replayed.review_id == first.review_id
    assert replayed.approved_at == first.approved_at
    assert sorted(service.storage_dir.glob('*.json')) == archive_files_before


def test_retried_approval_with_stale_revision_or_checksum_is_rejected_even_when_approved(review_case):
    store, service, _, _ = review_case
    run = store['run']
    sha = run.render_artifact.checksum_sha256
    approve(store, service, expected_revision=run.review_revision, expected_artifact_sha256=sha)

    with pytest.raises(HumanReviewError, match='STALE_REVIEW'):
        approve(store, service, expected_revision=run.review_revision + 1, expected_artifact_sha256=sha)
    with pytest.raises(HumanReviewError, match='STALE_REVIEW'):
        approve(store, service, expected_revision=run.review_revision, expected_artifact_sha256='f' * 64)


def test_changes_requested_rejects_stale_snapshot_and_replays_idempotently(review_case):
    store, service, _, _ = review_case
    run = store['run']
    sha = run.render_artifact.checksum_sha256

    with pytest.raises(HumanReviewError, match='STALE_REVIEW'):
        service.submit_review(
            run.id, 'editor', decision='CHANGES_REQUESTED', notes='Fix subtitle timing',
            expected_revision=run.review_revision + 1, expected_artifact_sha256=sha,
        )
    with pytest.raises(HumanReviewError, match='STALE_REVIEW'):
        service.submit_review(
            run.id, 'editor', decision='CHANGES_REQUESTED', notes='Fix subtitle timing',
            expected_revision=run.review_revision, expected_artifact_sha256='c' * 64,
        )

    first = service.submit_review(
        run.id, 'editor', decision='CHANGES_REQUESTED', notes='Fix subtitle timing',
        expected_revision=run.review_revision, expected_artifact_sha256=sha,
    )
    replayed = service.submit_review(
        run.id, 'editor', decision='CHANGES_REQUESTED', notes='Fix subtitle timing',
        expected_revision=run.review_revision, expected_artifact_sha256=sha,
    )
    assert replayed.review_id == first.review_id
    assert store['run'].status == ProductionRunStatus.CHANGES_REQUESTED


@pytest.mark.parametrize('field,value', [('expected_revision', 99), ('expected_artifact_sha256', 'e' * 64)])
def test_publish_rejects_stale_revision_or_checksum_from_client(review_case, field, value):
    store, service, bridge, _ = review_case
    run = store['run']
    approve(store, service, expected_revision=run.review_revision, expected_artifact_sha256=run.render_artifact.checksum_sha256)
    with pytest.raises(PublishingSafetyError, match='STALE_PUBLISH'):
        publish(store, bridge, **{field: value})
