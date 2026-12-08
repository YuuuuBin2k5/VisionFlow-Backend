"""Operator/producer commands on real PostgreSQL, no cloud models or publishing."""
import asyncio
import importlib
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from test_remote_render_repository import remote_pg_engine, register
from test_remote_render_integration import http_runtime, make_run
from test_remote_review_durability import completed_case, approve, discard_local_runs
from app.infrastructure.models import RenderJob
from app.infrastructure.render_job_repository import PostgresRenderJobRepository
from production.contracts import ProductionRunStatus, PublicationStatus
from production.orchestrator import orchestrator
from production.production_controller import _handle_get_run
from production.remote_render import enqueue_remote_render, cancel_remote_render, load_remote_run
from production.review_actions import edit_run, render_review
from production.review_policy import require_current_operator_approval
from production.tenant_scope import production_scope


def job_count(runtime, run_id):
    with Session(runtime.engine) as db:
        return db.scalar(select(func.count()).select_from(RenderJob).where(RenderJob.run_id == run_id))


def test_repeat_completed_render_preserves_artifact_qc_and_approval(completed_case, monkeypatch):
    runtime, run, job_id, service = completed_case
    record = approve(service, run)
    checksum, report_id = run.render_artifact.checksum_sha256, run.quality_report.report_id
    def no_upload(*args):
        pytest.fail('A duplicate command cannot upload inputs again')
    monkeypatch.setattr(runtime.storage, 'put_file', no_upload)
    assert render_review(run.id) == {'job_id': str(job_id), 'status': 'COMPLETED'}
    # Also exercise the producer entrypoint with the pre-approval snapshot.
    assert enqueue_remote_render(run).id == job_id
    current = _handle_get_run(run.id)
    assert current.status == ProductionRunStatus.APPROVED
    assert current.render_artifact.checksum_sha256 == checksum
    assert current.quality_report.report_id == report_id
    assert current.human_review.review_id == record.review_id
    assert job_count(runtime, run.id) == 1
    require_current_operator_approval(current)


def test_cancel_after_completion_is_durable_revokes_approval_and_cannot_revive(completed_case):
    runtime, run, job_id, service = completed_case
    approve(service, run)
    approved_snapshot = _handle_get_run(run.id).model_copy(deep=True)
    discard_local_runs()
    assert asyncio.run(orchestrator.cancel_run(run.id))
    cancelled = load_remote_run(run.id)
    assert cancelled.status == ProductionRunStatus.CANCELLED
    assert cancelled.review_revision == run.review_revision + 1
    assert cancelled.human_review is None
    assert cancelled.publication_status == PublicationStatus.NOT_APPROVED
    assert cancel_remote_render(run.id).review_revision == cancelled.review_revision
    discard_local_runs()
    assert asyncio.run(orchestrator.resume_run(run.id)).status == ProductionRunStatus.CANCELLED
    with pytest.raises(ValueError, match='RUN_CANCELLED'):
        enqueue_remote_render(run)
    with pytest.raises(ValueError, match='RUN_CANCELLED'):
        render_review(run.id)
    assert service.get_review(run.id) is None
    from production.publishing_bridge import PublishingBridge, PublicationRequest, PublishingSafetyError
    with pytest.raises(PublishingSafetyError, match='CANCELLED'):
        PublishingBridge().request_publication(PublicationRequest(run_id=run.id,
            platform='youtube', channel_id='test-channel', title='Offline', description='Offline'), run=approved_snapshot)
    with Session(runtime.engine) as db:
        assert db.get(RenderJob, job_id).status == 'COMPLETED'  # Immutable execution receipt.


def test_queued_cancel_after_cache_loss_rejects_late_worker_and_producer(http_runtime):
    runtime = http_runtime
    run, job_id, _, _ = make_run(runtime)
    with Session(runtime.engine) as db:
        register(db, 'desktop-a')
        claim = PostgresRenderJobRepository(db).claim_next_job('desktop-a')
        attempt = claim.attempt
    discard_local_runs()
    assert asyncio.run(orchestrator.cancel_run(run.id))
    with Session(runtime.engine) as db:
        repo = PostgresRenderJobRepository(db)
        with pytest.raises(PermissionError):
            repo.locked_owned_job(job_id, 'desktop-a', attempt)
        db.rollback()
        assert repo.get_job(job_id).retryable is False
    with pytest.raises(ValueError, match='RUN_CANCELLED'):
        enqueue_remote_render(run)
    assert job_count(runtime, run.id) == 1


def test_stale_revision_or_changed_timeline_cannot_enqueue(http_runtime, monkeypatch):
    runtime = http_runtime
    run, job_id, _, _ = make_run(runtime)
    with edit_run(run.id, invalidate=True):
        pass
    def no_upload(*args):
        pytest.fail('Reject stale input before uploading')
    monkeypatch.setattr(runtime.storage, 'put_file', no_upload)
    with pytest.raises(ValueError, match='STALE_RENDER_INPUT'):
        enqueue_remote_render(run)
    current = load_remote_run(run.id)
    current.editor_plan.scenes[0].narration = 'Uncommitted timeline mutation'
    with pytest.raises(ValueError, match='STALE_RENDER_INPUT'):
        enqueue_remote_render(current)
    assert job_count(runtime, run.id) == 1


def test_concurrent_producers_after_edit_create_one_new_job(http_runtime):
    runtime = http_runtime
    run, job_id, _, _ = make_run(runtime)
    with edit_run(run.id, invalidate=True):
        pass
    current = load_remote_run(run.id)
    barrier = Barrier(2)
    def produce(_):
        barrier.wait(timeout=10)
        try:
            return str(enqueue_remote_render(current.model_copy(deep=True)).id)
        except ValueError as exc:
            assert 'thao tác khác' in str(exc)
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(produce, range(2)))
    winner = next(result for result in results if result is not None)
    assert winner != str(job_id)
    assert all(result is None or result == winner for result in results)
    assert str(enqueue_remote_render(current).id) == winner
    assert job_count(runtime, run.id) == 2


def test_failed_job_requires_operator_retry_and_gets_new_revision(http_runtime):
    runtime = http_runtime
    run, original_id, _, _ = make_run(runtime)
    with Session(runtime.engine) as db:
        register(db, 'desktop-a')
        repo = PostgresRenderJobRepository(db)
        job = repo.claim_next_job('desktop-a')
        repo.fail_job(job.id, 'desktop-a', 'TEST_TERMINAL_FAILURE', 'offline test', False, attempt=job.attempt)
    with pytest.raises(ValueError, match='REMOTE_RENDER_RETRY_REQUIRED'):
        enqueue_remote_render(run)
    receipt = render_review(run.id)
    assert receipt['job_id'] != str(original_id)
    assert receipt['status'] == 'WAITING_FOR_WORKER'
    assert load_remote_run(run.id).review_revision == 1
    assert render_review(run.id) == receipt
    assert job_count(runtime, run.id) == 2


@pytest.mark.parametrize('operation', ['enqueue', 'cancel'])
def test_foreign_organization_cannot_mutate_queue(http_runtime, operation):
    runtime = http_runtime
    run, job_id, _, _ = make_run(runtime)
    with production_scope(str(uuid.uuid4())):
        with pytest.raises(PermissionError, match='organization'):
            enqueue_remote_render(run) if operation == 'enqueue' else cancel_remote_render(run.id)
    assert load_remote_run(run.id).status == ProductionRunStatus.WAITING_FOR_RENDER_WORKER
    with Session(runtime.engine) as db:
        assert db.get(RenderJob, job_id).status == 'WAITING_FOR_WORKER'


def test_enqueue_commit_failure_does_not_create_job_or_mutate_caller(http_runtime, monkeypatch):
    runtime = http_runtime
    run, job_id, _, _ = make_run(runtime)
    with edit_run(run.id, invalidate=True):
        pass
    current = load_remote_run(run.id)
    before = current.model_dump(mode='json')
    def fail_commit(session):
        raise RuntimeError('Test transaction failure')
    with monkeypatch.context() as patch:
        patch.setattr(Session, 'commit', fail_commit)
        with pytest.raises(RuntimeError, match='transaction failure'):
            enqueue_remote_render(current)
    assert current.model_dump(mode='json') == before
    assert job_count(runtime, run.id) == 1
    assert load_remote_run(run.id).status == ProductionRunStatus.EDITOR_PLAN_READY


def test_enqueue_cache_failure_still_returns_committed_job(http_runtime, monkeypatch):
    runtime = http_runtime
    run, job_id, _, _ = make_run(runtime)
    with edit_run(run.id, invalidate=True):
        pass
    current = load_remote_run(run.id)
    repo = importlib.import_module('production.repositories.run_repository').run_repository
    def fail_cache(value):
        raise OSError('Test cache unavailable')
    monkeypatch.setattr(repo, 'update', fail_cache)
    job = enqueue_remote_render(current)
    assert job.id != job_id and job.status == 'WAITING_FOR_WORKER'
    assert load_remote_run(run.id).status == ProductionRunStatus.WAITING_FOR_RENDER_WORKER


def test_cancel_http_after_cache_loss_and_conflicting_writer(http_runtime):
    import requests
    from production.production_controller import cancel_production_run
    from production.review_actions import guard_review_transaction
    runtime = http_runtime
    run, job_id, _, _ = make_run(runtime)
    runtime.app.add_api_route('/api/v1/production/runs/{run_id}/cancel', cancel_production_run, methods=['POST'])
    discard_local_runs()
    with Session(runtime.engine) as writer:
        guard_review_transaction(writer, run.id)
        response = requests.post(runtime.base + f'/api/v1/production/runs/{run.id}/cancel', timeout=10)
        assert response.status_code == 409
    assert load_remote_run(run.id).status == ProductionRunStatus.WAITING_FOR_RENDER_WORKER
    response = requests.post(runtime.base + f'/api/v1/production/runs/{run.id}/cancel', timeout=10)
    assert response.status_code == 200 and response.json()['success'] is True
    assert load_remote_run(run.id).status == ProductionRunStatus.CANCELLED


def test_initial_pipeline_handoff_restart_does_not_replay_providers(offline_production_runtime, remote_pg_engine, monkeypatch):
    from production import remote_render
    from production.contracts import AutoVideoRequest, InputMode
    from test_remote_render_integration import HttpObjectStorage
    import app.infrastructure.database as database
    executor, voice, renderer, resolver = offline_production_runtime
    storage = HttpObjectStorage()
    monkeypatch.setattr(remote_render, 'remote_render_enabled', lambda: True)
    monkeypatch.setattr(remote_render, 'load_remote_run', load_remote_run)
    monkeypatch.setattr(remote_render, 'get_artifact_storage', lambda: storage)
    monkeypatch.setattr(database, 'get_engine', lambda: remote_pg_engine)
    repo = importlib.import_module('production.repositories.run_repository').run_repository
    org = str(uuid.uuid4())
    with production_scope(org, 'test-editor'):
        run = executor.create_run(AutoVideoRequest(request_id='remote-pipeline', instruction='Offline pipeline',
            input_mode=InputMode.SCRIPT, raw_script='Nhìn bánh răng quay.', language='vi', target_duration_sec=5))
        asyncio.run(executor._execute_pipeline(run.id))
        result = load_remote_run(run.id)
        assert result.status == ProductionRunStatus.WAITING_FOR_RENDER_WORKER, result.error_message
        assert result.organization_id == org
        assert result.render_artifact is None and result.quality_report is None
        assert voice.synthesize_script.call_count == 1 and renderer.render.call_count == 0
        repo._runs.clear()
        for path in importlib.import_module('production.repositories.run_repository').STORAGE_DIR.glob('*.json'):
            path.unlink()
        restored = asyncio.run(executor.resume_run(run.id))
        assert restored.status == ProductionRunStatus.WAITING_FOR_RENDER_WORKER
        assert voice.synthesize_script.call_count == 1 and renderer.render.call_count == 0
        with Session(remote_pg_engine) as db:
            assert db.scalar(select(func.count()).select_from(RenderJob)) == 1


def test_completed_handoff_replay_does_not_run_final_qc_again(completed_case, monkeypatch):
    from production.contracts import ProductionStageRun
    from production.quality_orchestrator import quality_orchestrator
    runtime, run, job_id, service = completed_case
    report_id = run.quality_report.report_id
    repo = importlib.import_module('production.repositories.run_repository').run_repository
    run.stages = [ProductionStageRun(id='handoff-recovery', run_id=run.id, stage_name='render_handoff')]
    repo.update(run)
    def no_qc(*args, **kwargs):
        pytest.fail('The remote completion already owns the final QC receipt')
    monkeypatch.setattr(quality_orchestrator, 'run_post_render_qc', no_qc)
    asyncio.run(orchestrator._execute_pipeline(run.id, selected_stages=['render_handoff', 'final_qc']))
    assert load_remote_run(run.id).quality_report.report_id == report_id
    cached = repo.get(run.id)
    assert cached.status == ProductionRunStatus.NEEDS_REVIEW
    assert cached.stages[0].output_json['remote_job_id'] == str(job_id)
