"""Real PostgreSQL review authority, offline providers and encoded FFmpeg media."""
import asyncio
import importlib
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from test_remote_render_repository import remote_pg_engine
from test_remote_render_integration import http_runtime, make_run, config
from app.infrastructure.models import RenderJob
from production.contracts import ProductionRunStatus, PublicationStatus
from production.human_review import HumanReviewService, HumanReviewError
from production.orchestrator import orchestrator
from production.production_controller import _handle_get_run
from production.remote_render import load_remote_run
from production.review_actions import edit_run, guard_review_transaction
from production.review_policy import require_current_operator_approval
from production.tenant_scope import production_scope
from worker.remote_render_worker import RemoteRenderWorker


@pytest.fixture
def completed_case(http_runtime):
    run, job_id, _, _ = make_run(http_runtime)
    worker = RemoteRenderWorker(config(http_runtime))
    try:
        assert worker.run_once()
    finally:
        worker.shutdown()
    restored = load_remote_run(run.id)
    assert restored.status == ProductionRunStatus.NEEDS_REVIEW
    return http_runtime, restored, job_id, HumanReviewService(http_runtime.tmp / 'review-archive')


def approve(service, run):
    return service.submit_review(run.id, 'test-editor', notes='Operator reviewed unevaluated axes manually',
        expected_revision=run.review_revision, expected_artifact_sha256=run.render_artifact.checksum_sha256)


def discard_local_runs():
    module = importlib.import_module('production.repositories.run_repository')
    module.run_repository._runs.clear()
    for path in module.STORAGE_DIR.glob('*.json'):
        path.unlink()


def test_approval_survives_cache_loss_resume_and_stale_cached_approval(completed_case):
    runtime, run, job_id, service = completed_case
    record = approve(service, run)
    discard_local_runs()
    restored = asyncio.run(orchestrator.resume_run(run.id))
    assert restored.status == ProductionRunStatus.APPROVED
    assert restored.human_review.review_id == record.review_id
    assert service.get_review(run.id).review_id == record.review_id
    require_current_operator_approval(restored)

    # Retain stale local approval deliberately while a DB editor invalidates it.
    stale = restored.model_copy(deep=True)
    with edit_run(run.id, invalidate=True):
        pass
    repo = importlib.import_module('production.repositories.run_repository').run_repository
    repo._runs[run.id] = stale
    current = _handle_get_run(run.id)
    assert current.review_revision == 1 and current.human_review is None
    assert current.publication_status == PublicationStatus.NOT_APPROVED
    assert service.get_review(run.id) is None  # Historical archive is not authority.
    with pytest.raises(ValueError):
        require_current_operator_approval(current)
    with pytest.raises(HumanReviewError):
        approve(service, run)
    discard_local_runs()
    assert asyncio.run(orchestrator.resume_run(run.id)).human_review is None


def test_review_rejects_concurrent_edit_without_partial_decision(completed_case):
    runtime, run, job_id, service = completed_case
    with Session(runtime.engine) as writer:
        guard_review_transaction(writer, run.id)
        writer.scalar(select(RenderJob).where(RenderJob.id == job_id).with_for_update())
        with pytest.raises(HumanReviewError, match='thao tác khác'):
            approve(service, run)
        assert not list(service.storage_dir.glob('*.json'))
    assert load_remote_run(run.id).human_review is None
    assert approve(service, run).subject_sha256


def test_archive_failure_does_not_lose_durable_approval(completed_case, monkeypatch):
    runtime, run, job_id, service = completed_case
    def fail_archive(record):
        raise OSError('Test archive unavailable')
    monkeypatch.setattr(service, '_persist_review', fail_archive)
    record = approve(service, run)
    discard_local_runs()
    assert service.get_review(run.id).review_id == record.review_id
    require_current_operator_approval(load_remote_run(run.id))


def test_cache_failure_after_commit_keeps_approval_successful(completed_case, monkeypatch):
    runtime, run, job_id, service = completed_case
    repo = importlib.import_module('production.repositories.run_repository').run_repository
    def fail_cache(value):
        raise OSError('Test cache unavailable')
    monkeypatch.setattr(repo, 'update', fail_cache)
    record = approve(service, run)
    assert service.get_review(run.id).review_id == record.review_id
    require_current_operator_approval(load_remote_run(run.id))


def test_commit_failure_leaves_no_approval_or_archive(completed_case, monkeypatch):
    runtime, run, job_id, service = completed_case
    def fail_commit(session):
        raise RuntimeError('Test transaction failure')
    with monkeypatch.context() as patch:
        patch.setattr(Session, 'commit', fail_commit)
        with pytest.raises(RuntimeError, match='transaction failure'):
            approve(service, run)
    assert load_remote_run(run.id).human_review is None
    assert not list(service.storage_dir.glob('*.json'))


def test_remote_reader_and_review_reject_foreign_organization(completed_case):
    runtime, run, job_id, service = completed_case
    owner, foreign = str(uuid.uuid4()), str(uuid.uuid4())
    with Session(runtime.engine) as db:
        job = db.get(RenderJob, job_id)
        data = dict(job.render_spec_json)
        data['run_snapshot'] = {**data['run_snapshot'], 'organization_id': owner}
        job.render_spec_json = data
        db.commit()
    with production_scope(foreign):
        assert load_remote_run(run.id) is None
        assert service.get_review(run.id) is None
        with pytest.raises(HumanReviewError, match='organization'):
            approve(service, run)
    with production_scope(owner):
        assert load_remote_run(run.id).organization_id == owner


def test_remote_review_requires_durable_render_receipt(completed_case):
    runtime, run, job_id, service = completed_case
    run.id = 'missing_' + uuid.uuid4().hex
    with pytest.raises(HumanReviewError, match='REMOTE_RENDER_RECEIPT_REQUIRED'):
        approve(service, run)
