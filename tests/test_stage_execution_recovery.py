"""Offline providers with actual encoded video/audio, persistence and API retry."""
import asyncio
import importlib
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from production.contracts import (
    AssetCandidate, AssetResolutionResult, AutoVideoRequest, HumanReviewRecord,
    InputMode, ProductionRunStatus, PublicationStatus, RightsState, SceneAssetResolution, StageStatus,
)
from production.pipeline_stages import STAGE_VERSION
from production.remote_manifest import sha256_file

module = importlib.import_module('production.orchestrator')
runs = importlib.import_module('production.repositories.run_repository')


@pytest.fixture
def runtime(offline_production_runtime):
    return offline_production_runtime


def new_run(executor):
    return executor.create_run(AutoVideoRequest(request_id='offline-test', instruction='encoded fixture',
        input_mode=InputMode.SCRIPT, raw_script='Nhìn bánh răng quay.', language='vi', target_duration_sec=5))


def completed(runtime):
    executor, *_ = runtime
    run = new_run(executor)
    asyncio.run(executor._execute_pipeline(run.id))
    result = runs.run_repository.get(run.id)
    assert result.status == ProductionRunStatus.NEEDS_REVIEW, result.error_message
    assert result.render_artifact and Path(result.render_artifact.internal_file_path).is_file()
    return result


def test_initial_execution_then_disk_resume_reuses_real_outputs(runtime):
    executor, voice, renderer, resolver = runtime
    run = completed(runtime)
    checksum = run.render_artifact.checksum_sha256
    assert sha256_file(Path(run.render_artifact.internal_file_path)) == checksum
    assert run.quality_report.score is None
    assert run.full_live_e2e is False
    assert all(s.output_version == STAGE_VERSION and s.output_hash for s in run.stages)
    counts = (voice.synthesize_script.call_count, renderer.render.call_count, resolver.call_count)
    runs.run_repository._runs.clear()
    restored = asyncio.run(executor.resume_run(run.id))
    assert restored.status == ProductionRunStatus.NEEDS_REVIEW, restored.error_message
    assert restored.render_artifact.checksum_sha256 == checksum
    assert (voice.synthesize_script.call_count, renderer.render.call_count, resolver.call_count) == counts
    assert next(s for s in restored.stages if s.stage_name == 'tts_timing').is_cached


def test_retry_voice_recreates_audio_and_render_without_asset_or_script_reexecution(runtime):
    executor, voice, renderer, resolver = runtime
    run = completed(runtime)
    original_time = run.render_artifact.rendered_at
    upstream_counts = {name: executor.get_execution_count(run.id, name) for name in ('script_generation', 'asset_resolution')}
    run = run.model_copy(deep=True)
    run.human_review = HumanReviewRecord(run_id=run.id, reviewer='test-editor', decision='APPROVED')
    run.publication_status = PublicationStatus.APPROVED
    runs.run_repository.update(run)
    asyncio.run(executor.retry_stage(run.id, 'tts_timing'))
    result = runs.run_repository.get(run.id)
    assert result.status == ProductionRunStatus.NEEDS_REVIEW, result.error_message
    assert voice.synthesize_script.call_count == 2
    assert renderer.render.call_count == 2
    assert resolver.call_count == 1
    assert result.render_artifact.rendered_at != original_time
    assert result.human_review is None and result.publication_status == PublicationStatus.NOT_APPROVED
    assert result.review_revision == 1
    assert {name: executor.get_execution_count(run.id, name) for name in upstream_counts} == upstream_counts


def test_retry_visual_preserves_existing_tts(runtime):
    executor, voice, renderer, resolver = runtime
    run = completed(runtime)
    asyncio.run(executor.retry_stage(run.id, 'visual_planning'))
    result = runs.run_repository.get(run.id)
    assert result.status == ProductionRunStatus.NEEDS_REVIEW, result.error_message
    assert voice.synthesize_script.call_count == 1
    assert renderer.render.call_count == 2
    assert resolver.call_count == 2


def test_failed_tts_is_failed_checkpoint_and_retry_executes_provider(runtime):
    executor, voice, renderer, resolver = runtime
    voice.synthesize_script.side_effect = RuntimeError('offline provider failure')
    run = new_run(executor)
    asyncio.run(executor._execute_pipeline(run.id))
    failed = runs.run_repository.get(run.id)
    stage = next(s for s in failed.stages if s.stage_name == 'tts_timing')
    assert failed.status == ProductionRunStatus.FAILED
    assert stage.status == StageStatus.FAILED and stage.output_json is None
    assert renderer.render.call_count == 0
    voice.synthesize_script.side_effect = None
    asyncio.run(executor.retry_stage(run.id, 'tts_timing'))
    result = runs.run_repository.get(run.id)
    assert result.status == ProductionRunStatus.NEEDS_REVIEW, result.error_message
    assert voice.synthesize_script.call_count == 2 and renderer.render.call_count == 1
    assert resolver.call_count == 1


def test_failed_render_retry_creates_video_without_calling_tts_again(runtime):
    executor, voice, renderer, resolver = runtime
    renderer.render.side_effect = RuntimeError('offline render failure')
    run = new_run(executor)
    asyncio.run(executor._execute_pipeline(run.id))
    failed = runs.run_repository.get(run.id)
    assert next(s for s in failed.stages if s.stage_name == 'render_handoff').status == StageStatus.FAILED
    assert failed.render_artifact is None
    renderer.render.side_effect = None
    asyncio.run(executor.retry_stage(run.id, 'render_handoff'))
    result = runs.run_repository.get(run.id)
    assert result.status == ProductionRunStatus.NEEDS_REVIEW, result.error_message
    assert Path(result.render_artifact.internal_file_path).is_file()
    assert voice.synthesize_script.call_count == 1 and resolver.call_count == 1
    assert renderer.render.call_count == 2


def test_supplied_editor_plan_cannot_read_another_tenant_file(runtime):
    import uuid
    from production.tenant_scope import production_scope
    executor, _, renderer, _ = runtime
    prior = completed(runtime)
    count = renderer.render.call_count
    with production_scope(str(uuid.uuid4())):
        run = executor.create_run(AutoVideoRequest(request_id='forged-plan', input_mode=InputMode.JSON,
            structured_payload=prior.editor_plan.model_dump(mode='json')))
        asyncio.run(executor._execute_pipeline(run.id))
        result = runs.run_repository.get(run.id)
        assert result.status == ProductionRunStatus.FAILED
        assert result.stages[0].status == StageStatus.FAILED
        assert renderer.render.call_count == count


def test_supplied_editor_plan_can_render_owned_uploaded_media(runtime):
    import uuid
    from production.tenant_scope import production_scope, upload_root
    executor, voice, renderer, _ = runtime
    prior = completed(runtime)
    with production_scope(str(uuid.uuid4())):
        root = upload_root()
        root.mkdir(parents=True)
        def materialize(value):
            if isinstance(value, dict):
                return {key: materialize(item) for key, item in value.items()}
            if isinstance(value, list):
                return [materialize(item) for item in value]
            if isinstance(value, str) and value and len(value) < 240 and Path(value).is_file():
                source = Path(value)
                target = root / source.name
                target.write_bytes(source.read_bytes())
                return str(target)
            return value
        plan = materialize(prior.editor_plan.model_dump(mode='json'))
        run = executor.create_run(AutoVideoRequest(request_id='owned-plan', input_mode=InputMode.JSON, structured_payload=plan))
        asyncio.run(executor._execute_pipeline(run.id))
        result = runs.run_repository.get(run.id)
        assert result.status == ProductionRunStatus.NEEDS_REVIEW, result.error_message
        assert result.render_artifact and renderer.render.call_count == 2
        assert voice.synthesize_script.call_count == 1


def test_resume_does_not_overwrite_an_approved_revision(runtime):
    executor, voice, renderer, _ = runtime
    run = completed(runtime)
    run.status = ProductionRunStatus.APPROVED
    runs.run_repository.update(run)
    result = asyncio.run(executor.resume_run(run.id))
    assert result.status == ProductionRunStatus.APPROVED
    assert voice.synthesize_script.call_count == 1 and renderer.render.call_count == 1


def test_stage_without_operation_result_cannot_report_real_success(runtime):
    executor, *_ = runtime
    run = new_run(executor)
    with pytest.raises(ValueError):
        asyncio.run(executor._run_stage_idempotent(run.id, 'input_normalization', {}, 5, operation=lambda _: {'status': 'ok'}))
    stage = runs.run_repository.get(run.id).stages[0]
    assert stage.status == StageStatus.FAILED and stage.execution_mode == 'NOT_RUN'
    assert stage.output_json is None


def test_stale_completion_cannot_overwrite_new_revision(runtime):
    executor, *_ = runtime
    run = new_run(executor)
    def edit_during_operation(_):
        newer = runs.run_repository.get(run.id).model_copy(deep=True)
        newer.review_revision += 1
        newer.status = ProductionRunStatus.EDITOR_PLAN_READY
        runs.run_repository.update(newer)
        return run.request.model_dump(mode='json')
    with pytest.raises(ValueError, match='STALE_STAGE_RESULT'):
        asyncio.run(executor._run_stage_idempotent(run.id, 'input_normalization', {}, 5, operation=edit_during_operation))
    result = runs.run_repository.get(run.id)
    assert result.review_revision == 1 and result.status == ProductionRunStatus.EDITOR_PLAN_READY
    assert result.stages[0].status != StageStatus.COMPLETED


def test_disk_failure_never_enters_success_cache(runtime, monkeypatch):
    executor, *_ = runtime
    run = new_run(executor)
    monkeypatch.setattr(os, 'replace', Mock(side_effect=OSError('disk full')))
    with pytest.raises(OSError, match='Could not persist'):
        asyncio.run(executor._run_stage_idempotent(run.id, 'input_normalization', {}, 5))
    assert runs.run_repository.get(run.id).stages[0].status == StageStatus.PENDING


def test_completion_persist_failure_cannot_expose_completed_in_memory(runtime, monkeypatch):
    executor, *_ = runtime
    run = new_run(executor)
    original = os.replace
    observed = []
    def replace(source, target):
        if len(observed) == 1:
            observed.append(runs.run_repository.get(run.id).stages[0].status)
            raise OSError('disk full at completion')
        observed.append(runs.run_repository.get(run.id).stages[0].status)
        return original(source, target)
    monkeypatch.setattr(os, 'replace', replace)
    with pytest.raises(OSError, match='Could not persist'):
        asyncio.run(executor._run_stage_idempotent(run.id, 'input_normalization', {}, 5))
    assert StageStatus.COMPLETED not in observed
    assert runs.run_repository.get(run.id).stages[0].status == StageStatus.FAILED


def test_ingest_failure_is_not_an_empty_success(runtime):
    from production.contracts import SourceInput, SourceKind
    executor, voice, renderer, _ = runtime
    run = new_run(executor)
    run.request.sources = [SourceInput(source_id='missing', kind=SourceKind.VIDEO, file_ref='not-present.mp4')]
    from production.execution_intent import bind_execution_intent
    bind_execution_intent(run)
    runs.run_repository.update(run)
    asyncio.run(executor._execute_pipeline(run.id))
    result = runs.run_repository.get(run.id)
    stage = next(s for s in result.stages if s.stage_name == 'source_ingest')
    assert result.status == ProductionRunStatus.FAILED
    assert stage.status == StageStatus.FAILED and stage.output_json is None
    assert voice.synthesize_script.call_count == 0 and renderer.render.call_count == 0


def test_duplicate_pipeline_and_retry_are_rejected_while_running(runtime):
    executor, *_ = runtime
    run = new_run(executor)
    async def exercise():
        import threading
        lock = threading.Lock()
        executor._execution_locks[run.id] = lock
        with lock:
            with pytest.raises(ValueError, match='RUN_EXECUTION_BUSY'):
                await executor._execute_pipeline(run.id)
            with pytest.raises(ValueError, match='RUN_EXECUTION_BUSY'):
                await executor.retry_stage(run.id, 'input_normalization')
    asyncio.run(exercise())
    assert executor.get_execution_count(run.id, 'input_normalization') == 0


def test_http_retry_returns_real_updated_run_and_hides_artifact_path(runtime):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from production.production_controller import router
    executor, voice, renderer, _ = runtime
    run = completed(runtime)
    app = FastAPI()
    # Router command integration only; the app.main access boundary is covered
    # separately in test_production_tenant_boundary.py.
    app.include_router(router)
    response = TestClient(app).post(f'/production/runs/{run.id}/retry', json={'stage_name': 'tts_timing'})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['status'] == 'NEEDS_REVIEW'
    assert 'internal_file_path' not in result['render_artifact']
    assert voice.synthesize_script.call_count == 2 and renderer.render.call_count == 2


@pytest.mark.parametrize('defect', ['changed_input', 'corrupt_output', 'missing_audio'])
def test_resume_refuses_invalid_cache_without_provider_calls(runtime, defect):
    executor, voice, renderer, resolver = runtime
    run = completed(runtime)
    counts = (voice.synthesize_script.call_count, renderer.render.call_count, resolver.call_count)
    if defect == 'changed_input':
        run.request.raw_script = 'Nội dung mới.'
    elif defect == 'corrupt_output':
        next(s for s in run.stages if s.stage_name == 'script_generation').output_json['title'] = 'changed'
    else:
        Path(next(s for s in run.stages if s.stage_name == 'tts_timing').output_json['items'][0]['audio_file_path']).unlink()
    runs.run_repository.update(run)
    if defect == 'changed_input':
        with pytest.raises(ValueError, match='EXECUTION_SCOPE_CHANGED'):
            asyncio.run(executor.resume_run(run.id))
    else:
        asyncio.run(executor.resume_run(run.id))
        assert runs.run_repository.get(run.id).status == ProductionRunStatus.FAILED
    assert (voice.synthesize_script.call_count, renderer.render.call_count, resolver.call_count) == counts
