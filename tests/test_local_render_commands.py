"""Real encoded local rendering uses shared stages, QC and cancellation fence."""
import asyncio
import importlib
import subprocess
import uuid
from threading import Event

import imageio_ffmpeg
import pytest

from production.contracts import (AutoVideoRequest, ProductionRun, ProductionRunStatus,
    EditorPlan, ScenePlan, ShotPlan, AudioTrackPlan, AudioClipPlan, StageStatus)
from production.pipeline_stages import STAGE_VERSION
from production.review_actions import render_review
from production.tenant_scope import current_scope, production_scope


@pytest.fixture
def local_case(offline_production_runtime, tmp_path, monkeypatch):
    executor, voice, renderer, resolver = offline_production_runtime
    repo = importlib.import_module('production.repositories.run_repository').run_repository
    audio = tmp_path / 'voice.wav'
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), '-y', '-f', 'lavfi', '-i',
        'sine=frequency=440:duration=2', str(audio)], check=True, capture_output=True, timeout=20)
    plan = EditorPlan(plan_id='local-review-plan', plan_type='FINAL', is_render_ready=True,
        duration_seconds=2, total_duration_sec=2,
        scenes=[ScenePlan(scene_id='s1', narration='Encoded local test', duration_seconds=2,
            actual_duration_seconds=2, timeline_end=2, audio_file_path=str(audio),
            shots=[ShotPlan(shot_id='shot1', asset_id='encoded', media_url=str(tmp_path / 'fixture.mp4'),
                duration_sec=2, timeline_end=2)])],
        audio_track=AudioTrackPlan(clips=[AudioClipPlan(clip_id='voice1', file_path=str(audio), duration_sec=2)]))
    run = ProductionRun(id='run_local_commands', request=AutoVideoRequest(request_id='local', instruction='Offline render'),
        editor_plan=plan, status=ProductionRunStatus.EDITOR_PLAN_READY)
    done, seen = Event(), []
    actual = executor._execute_pipeline
    async def observed(*args, **kwargs):
        seen.append(current_scope())
        try:
            return await actual(*args, **kwargs)
        finally:
            done.set()
    monkeypatch.setattr(executor, '_execute_pipeline', observed)
    return executor, renderer, repo, run, done, seen


def test_local_review_render_runs_shared_qc_and_preserves_tenant_context(local_case):
    executor, renderer, repo, run, done, seen = local_case
    org = str(uuid.uuid4())
    with production_scope(org, 'local-editor'):
        repo.create(run)
        receipt = render_review(run.id)
        assert receipt['status'] == 'RENDERING'
        assert done.wait(45), 'Local render thread did not finish'
        result = repo.get(run.id)
        assert result.status == ProductionRunStatus.NEEDS_REVIEW, result.error_message
        assert result.quality_report.score is None
        assert result.render_artifact.checksum_sha256
        assert result.review_revision == 1
        for name in ('render_handoff', 'final_qc'):
            stage = next(s for s in result.stages if s.stage_name == name)
            assert stage.status == StageStatus.COMPLETED
            assert stage.output_version == STAGE_VERSION and stage.output_hash
        assert seen[0].organization_id == org and seen[0].subject == 'local-editor'
        assert renderer.render.call_count == 1


def test_local_duplicate_and_late_render_after_cancel_cannot_replace_state(local_case, monkeypatch):
    executor, renderer, repo, run, done, seen = local_case
    repo.create(run)
    entered, release = Event(), Event()
    actual_render = renderer.render
    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(15), 'Cancellation test did not release renderer'
        return actual_render(*args, **kwargs)
    monkeypatch.setattr(renderer, 'render', delayed)
    receipt = render_review(run.id)
    try:
        assert entered.wait(10)
        assert render_review(run.id) == receipt
        assert asyncio.run(executor.cancel_run(run.id))
        with pytest.raises(ValueError, match='RUN_CANCELLED'):
            render_review(run.id)
    finally:
        release.set()
    assert done.wait(45), 'Local render thread did not finish'
    result = repo.get(run.id)
    assert result.status == ProductionRunStatus.CANCELLED
    assert result.review_revision == 2
    assert result.render_artifact is None and result.quality_report is None and result.human_review is None
    assert next(s for s in result.stages if s.stage_name == 'render_handoff').status != StageStatus.COMPLETED
