"""Crash recovery scope, responsive cancellation and explicit HTTP recovery."""
import asyncio
import importlib
import os
from pathlib import Path
import subprocess
import sys
import textwrap
import time
import uuid
from threading import Event, Thread
from unittest.mock import AsyncMock, Mock

import pytest

from production.contracts import AutoVideoRequest, ProductionRunStatus, StageStatus
from production.execution_intent import bind_execution_intent
from production.orchestrator import orchestrator
from production.tenant_scope import production_scope
from test_production_tenant_boundary import boundary, ORG_A, ORG_B


def test_first_persisted_run_already_has_authorized_execution_intent(offline_production_runtime, monkeypatch):
    from production.execution_intent import execution_stages
    from production.repositories.run_repository import run_repository

    executor, *_ = offline_production_runtime
    save = run_repository.create

    def verify_first_write(run):
        assert run.organization_id == str(ORG_A)
        assert run.execution_intent.actor_id == "original-editor"
        assert execution_stages(run)
        return save(run)

    create = Mock(side_effect=verify_first_write)
    update = Mock(side_effect=AssertionError("Initial intent must be part of the first write"))
    monkeypatch.setattr(run_repository, "create", create)
    monkeypatch.setattr(run_repository, "update", update)
    with production_scope(str(ORG_A), "original-editor"):
        run = executor.create_run(AutoVideoRequest(request_id="first-write", instruction="Offline setup"))
    create.assert_called_once_with(run)
    update.assert_not_called()


def test_abrupt_process_exit_during_local_render_resumes_only_saved_command(offline_production_runtime, tmp_path, monkeypatch):
    executor, voice, renderer, resolver = offline_production_runtime
    child_root = tmp_path / 'crashed-process'
    child_root.mkdir()
    organization_id = str(uuid.uuid4())
    script = textwrap.dedent('''
        import os, sys
        from pathlib import Path
        from threading import Event
        import pytest
        sys.path.insert(0, str(Path.cwd() / 'tests'))
        import conftest
        from test_local_render_commands import local_case
        from production.review_actions import render_review
        from production.tenant_scope import production_scope
        root = Path(sys.argv[1])
        patch = pytest.MonkeyPatch()
        runtime = conftest.offline_production_runtime.__wrapped__(root, patch)
        executor, renderer, repo, run, done, seen = local_case.__wrapped__(runtime, root, patch)
        renderer.render = lambda *args, **kwargs: os._exit(23)
        with production_scope(sys.argv[2], 'original-editor'):
            repo.create(run)
            render_review(run.id)
        Event().wait(60)
        raise AssertionError('Render stage was never reached')
    ''')
    result = subprocess.run([sys.executable, '-c', script, str(child_root), organization_id],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=90)
    assert result.returncode == 23, (result.stdout + result.stderr)[-2000:]
    runs = importlib.import_module('production.repositories.run_repository')
    monkeypatch.setattr(runs, 'STORAGE_DIR', child_root / 'runs')
    monkeypatch.setattr(runs.run_repository, '_runs', {})
    with production_scope(organization_id, 'recovery-editor'):
        saved = runs.run_repository.get('run_local_commands')
        assert saved.status == ProductionRunStatus.RENDERING
        assert saved.execution_intent.stages == ['render_handoff', 'final_qc']
        assert saved.execution_intent.actor_id == 'original-editor'
        assert next(s for s in saved.stages if s.stage_name == 'render_handoff').status == StageStatus.RUNNING
        restored = asyncio.run(executor.resume_run(saved.id, expected_revision=1))
        assert restored.status == ProductionRunStatus.NEEDS_REVIEW, restored.error_message
        assert restored.render_artifact.checksum_sha256 and restored.quality_report.score is None
    assert voice.synthesize_script.call_count == 0 and resolver.call_count == 0
    assert renderer.render.call_count == 1
    assert executor.get_execution_count(saved.id, 'script_generation') == 0


def test_resume_never_replays_ambiguous_provider_work(offline_production_runtime):
    executor, voice, renderer, resolver = offline_production_runtime
    run = executor.create_run(AutoVideoRequest(request_id='interrupted', instruction='Offline'))
    next(s for s in run.stages if s.stage_name == 'research_story').status = StageStatus.RUNNING
    repo = importlib.import_module('production.repositories.run_repository').run_repository
    repo.update(run)
    with pytest.raises(ValueError, match='EXECUTION_OUTCOME_UNRESOLVED'):
        asyncio.run(executor.resume_run(run.id))
    assert executor.get_execution_count(run.id, 'research_story') == 0
    assert voice.synthesize_script.call_count == 0 and resolver.call_count == 0


def test_blocking_provider_keeps_api_responsive_and_cancel_holds_execution_until_outcome(offline_production_runtime, monkeypatch):
    import httpx
    from fastapi import FastAPI
    module = importlib.import_module('production.orchestrator')
    executor, voice, renderer, resolver = offline_production_runtime
    entered, release = Event(), Event()
    original = module.research_agent.generate_fact_pack
    def slow(**kwargs):
        entered.set()
        assert release.wait(5), 'Test did not release provider'
        return original(**kwargs)
    monkeypatch.setattr(module.research_agent, 'generate_fact_pack', slow)
    run = executor.create_run(AutoVideoRequest(request_id='responsive', instruction='Offline research'))
    app = FastAPI()
    @app.get('/ping')
    async def ping():
        return {'responding': True}
    async def exercise():
        started = time.monotonic()
        task = asyncio.create_task(executor._execute_pipeline(run.id, selected_stages=['research_story']))
        try:
            assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 2), timeout=.75)
            assert time.monotonic() - started < .75
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
                assert (await asyncio.wait_for(client.get('/ping'), .5)).status_code == 200
            assert await executor.cancel_run(run.id)
            task.cancel()
            await asyncio.sleep(.02)
            assert not task.done() and executor._execution_locks[run.id].locked()
            task.cancel()  # Repeated cancellation cannot release the provider lease early.
            await asyncio.sleep(.02)
            with pytest.raises(ValueError, match='RUN_EXECUTION_BUSY'):
                await executor._execute_pipeline(run.id)
        finally:
            release.set()
            try:
                await task
            except asyncio.CancelledError:
                pass
        current = executor.get_run(run.id)
        assert current.status == ProductionRunStatus.CANCELLED
        assert current.fact_pack is None and current.story_plan is None
        assert not executor._execution_locks[run.id].locked()
    asyncio.run(exercise())


def test_resume_http_requires_membership_revision_and_safe_checkpoint(boundary, monkeypatch):
    _, client, login = boundary
    from production.contracts import StageStatus
    with production_scope(ORG_A, 'editor-a'):
        run = orchestrator.create_run(AutoVideoRequest(request_id='api-resume', instruction='Offline setup'))
    launch = AsyncMock()
    monkeypatch.setattr(orchestrator, 'start_run', launch)
    path = f'/api/v1/production/runs/{run.id}/resume'
    headers = {'X-Organization-ID': ORG_A}
    assert client.post(path, headers=headers, json={'expected_revision': 0}).status_code == 401
    login('editor-b')
    assert client.post(path, headers={'X-Organization-ID': ORG_B}, json={'expected_revision': 0}).status_code == 404
    login('viewer-a')
    assert client.post(path, headers=headers, json={'expected_revision': 0}).status_code == 403
    login()
    assert client.post(path, headers=headers, json={}).status_code == 422
    assert client.post(path, headers=headers, json={'expected_revision': 1}).status_code == 409
    response = client.post(path, headers=headers, json={'expected_revision': 0})
    assert response.status_code == 200 and response.json()['accepted'] is True
    assert launch.await_count == 1
    launch.reset_mock()
    repo = importlib.import_module('production.repositories.run_repository').run_repository
    with production_scope(ORG_A):
        current = repo.get(run.id).model_copy(deep=True)
        next(s for s in current.stages if s.stage_name == 'research_story').status = StageStatus.RUNNING
        repo.update(current)
    response = client.post(path, headers=headers, json={'expected_revision': 0})
    assert response.status_code == 409 and 'đối soát' in response.json()['detail']
    assert response.headers['X-VisionFlow-Error-Code'] == 'EXECUTION_OUTCOME_UNRESOLVED'
    launch.assert_not_called()


def test_loop_shutdown_keeps_ownership_until_blocking_work_settles(offline_production_runtime, monkeypatch):
    module = importlib.import_module('production.orchestrator')
    executor, voice, renderer, resolver = offline_production_runtime
    entered, release, main_returned = Event(), Event(), Event()
    original = module.research_agent.generate_fact_pack
    def slow(**kwargs):
        entered.set()
        assert release.wait(5)
        return original(**kwargs)
    monkeypatch.setattr(module.research_agent, 'generate_fact_pack', slow)
    run = executor.create_run(AutoVideoRequest(request_id='shutdown', instruction='Offline'))
    async def main():
        asyncio.create_task(executor._execute_pipeline(run.id, selected_stages=['research_story']))
        while not entered.is_set():
            await asyncio.sleep(.01)
        main_returned.set()
        # asyncio.run will cancel all Tasks as main returns.
    thread = Thread(target=lambda: asyncio.run(main()))
    thread.start()
    try:
        assert main_returned.wait(2)
        time.sleep(.05)
        assert executor._execution_locks[run.id].locked()
    finally:
        release.set()
        thread.join(timeout=10)
    assert not thread.is_alive()
    assert not executor._execution_locks[run.id].locked()


def test_render_timeout_is_visible_failure_without_artifact(tmp_path, monkeypatch):
    import production.canonical_renderer as canonical
    renderer = canonical.CanonicalFFmpegRenderer(ffmpeg_bin='fixture-ffmpeg', ffprobe_bin='fixture-probe')
    spec = canonical.CanonicalRenderSpec(run_id='deadline', output_path=tmp_path / 'output.mp4', duration_seconds=2)
    def timeout(*args, **kwargs):
        assert kwargs['timeout'] == 600
        raise subprocess.TimeoutExpired(args[0], 600)
    monkeypatch.setattr(canonical.subprocess, 'run', timeout)
    monkeypatch.delenv('VISIONFLOW_RENDER_TIMEOUT_SECONDS', raising=False)
    with pytest.raises(canonical.CanonicalRenderError, match='RENDER_TIMEOUT:'):
        renderer.render(spec)
    assert not spec.output_path.exists()
    monkeypatch.setenv('VISIONFLOW_RENDER_TIMEOUT_SECONDS', '0')
    with pytest.raises(canonical.CanonicalRenderError, match='CONFIG_INVALID'):
        renderer.render(spec)


def test_browser_recovery_conflict_then_real_render(offline_production_runtime, tmp_path, monkeypatch):
    if os.getenv('VISIONFLOW_RUN_RECOVERY_BROWSER_TESTS') != '1':
        pytest.skip('Opt-in native Edge test; no paid providers')
    import json
    from fastapi.responses import HTMLResponse, Response
    from test_local_render_commands import local_case
    from test_remote_render_integration import serve
    from production.contracts import ProductionStageRun
    browser = os.getenv('VISIONFLOW_TEST_BROWSER', r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe')
    assert Path(browser).is_file(), 'Set VISIONFLOW_TEST_BROWSER to an installed Chromium browser'
    context_root = tmp_path / 'browser-api'
    context_root.mkdir()
    app, client, login = boundary.__wrapped__(context_root, monkeypatch)
    login()
    executor, renderer, repo, run, done, seen = local_case.__wrapped__(offline_production_runtime, tmp_path, monkeypatch)
    run.status = ProductionRunStatus.RENDERING
    run.stages = [ProductionStageRun(id='ambiguous', run_id=run.id, stage_name='research_story', status=StageStatus.RUNNING)]
    with production_scope(ORG_A, 'editor-a'):
        repo.create(run)
        bind_execution_intent(run, ['research_story'])
        repo.update(run)
    @app.post('/browser-test/ready')
    def ready():
        with production_scope(ORG_A, 'editor-a'):
            current = repo.get(run.id).model_copy(deep=True)
            current.review_revision += 1
            current.stages = [ProductionStageRun(id=name, run_id=run.id, stage_name=name) for name in ('render_handoff', 'final_qc')]
            bind_execution_intent(current, ['render_handoff', 'final_qc'])
            repo.update(current)
        return {'ready': True}
    frontend = Path(__file__).resolve().parents[2] / 'VisionFlow_Client'
    bundle = tmp_path / 'recovery.js'
    @app.get('/recovery.js')
    def javascript():
        return Response(bundle.read_bytes(), media_type='text/javascript')
    @app.get('/recovery-test')
    def html():
        return HTMLResponse('<head><meta name="viewport" content="width=device-width, initial-scale=1"><link rel="stylesheet" href="/recovery.css"></head><body style="background:#0f172a;color:white;margin:24px"><div id="root"></div><script type="module" src="/recovery.js"></script></body>')
    @app.get('/recovery.css')
    def stylesheet():
        css = next((frontend / 'dist/assets').glob('index-*.css'))
        return Response(css.read_text(encoding='utf-8'), media_type='text/css')
    with serve(app) as base:
        subprocess.run(['node', str(frontend / 'node_modules/esbuild/bin/esbuild'), str(frontend / 'tests/review-harness.tsx'),
            '--bundle', '--format=esm', '--loader:.tsx=tsx', '--outfile=' + str(bundle),
            '--define:import.meta.env=' + json.dumps({'VITE_VISIONFLOW_API_URL': base + '/api/v1'})],
            cwd=frontend, check=True, capture_output=True, timeout=30)
        result = subprocess.run(['node', str(frontend / 'tests/recovery-browser.mjs'),
            base + f'/recovery-test?run_id={run.id}&panel=1', str(tmp_path / 'edge-profile'), browser, ORG_A, run.id],
            cwd=frontend, capture_output=True, text=True, timeout=90)
        assert result.returncode == 0, result.stdout + result.stderr
        print(result.stdout)
