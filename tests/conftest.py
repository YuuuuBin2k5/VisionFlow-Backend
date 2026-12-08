"""
Global pytest configuration for VisionFlow Backend tests.
Ensures tests run deterministically offline using development repositories,
preventing remote database latency or external cloud API deadlocks during test runs.
"""

import os
import pytest
from production.repositories.source_repository import set_repositories_mode

os.environ["VISIONFLOW_USE_DEV_REPOSITORIES"] = "1"
os.environ["VISIONFLOW_ALLOW_INSECURE_DB"] = "true"
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:5432/testdb?sslmode=require")

@pytest.fixture(autouse=True)
def ensure_dev_repositories_for_retrieval(monkeypatch, request):
    if "alembic_postgres" in request.node.nodeid:
        monkeypatch.delenv("VISIONFLOW_USE_DEV_REPOSITORIES", raising=False)
        return
    monkeypatch.setenv("VISIONFLOW_USE_DEV_REPOSITORIES", "1")
    monkeypatch.setenv("VISIONFLOW_ALLOW_INSECURE_DB", "true")
    set_repositories_mode(use_dev=True)


@pytest.fixture
def offline_production_runtime(tmp_path, monkeypatch):
    import importlib
    import subprocess
    from unittest.mock import AsyncMock, Mock
    import imageio_ffmpeg
    import requests
    import urllib.request
    from google import genai
    from production.contracts import AssetResolutionResult, SceneAssetResolution, AssetCandidate, RightsState
    module = importlib.import_module('production.orchestrator')
    runs = importlib.import_module('production.repositories.run_repository')
    sources = importlib.import_module('production.repositories.source_repository')
    monkeypatch.setattr(requests.sessions.Session, 'request', Mock(side_effect=AssertionError('Offline fixture forbids external HTTP')))
    monkeypatch.setattr(urllib.request, 'urlopen', Mock(side_effect=AssertionError('Offline fixture forbids external downloads')))
    monkeypatch.setattr(genai, 'Client', Mock(side_effect=AssertionError('Offline fixture forbids cloud models')))
    monkeypatch.setattr(sources, 'source_repository', sources.DevelopmentSourceRepository(tmp_path / 'sources'))
    monkeypatch.setattr(sources, 'scene_repository', sources.DevelopmentSceneRepository(tmp_path / 'scenes'))
    monkeypatch.setattr(sources, 'embedding_repository', sources.DevelopmentBruteForceRepository(tmp_path / 'vectors'))
    from production import remote_render, thumbnail_generator, tts_service
    from production.render_handoff import RenderHandoffEngine
    from production.tts_service import DeterministicMockTTSProvider, TTSService
    from production.visual_planner import LocalVisualPlannerProvider, VisualPlanner
    monkeypatch.setattr(runs, 'STORAGE_DIR', tmp_path / 'runs')
    runs.STORAGE_DIR.mkdir()
    monkeypatch.setattr(runs.run_repository, '_runs', {})
    monkeypatch.setattr(module.orchestrator, '_execution_locks', {})
    monkeypatch.setattr(module.orchestrator, '_stage_execution_counts', {})
    monkeypatch.setattr(remote_render, 'remote_render_enabled', lambda: False)
    monkeypatch.setattr(remote_render, 'load_remote_run', lambda *args, **kwargs: None)
    monkeypatch.setenv('VISIONFLOW_RENDER_POLICY', 'LOCAL_ONLY')
    monkeypatch.setenv('VISIONFLOW_UPLOADS_DIR', str(tmp_path / 'uploads'))
    monkeypatch.setattr(tts_service, 'CACHE_DIR', tmp_path / 'tts')
    monkeypatch.setattr(thumbnail_generator.thumbnail_generator, 'generate_thumbnails', Mock(return_value=[]))
    monkeypatch.setattr(module.embedding_service, 'search_scenes', Mock(return_value=[]))
    monkeypatch.setattr(module, 'visual_planner', VisualPlanner(provider=LocalVisualPlannerProvider()))
    from production.research_service import ResearchAgent, LocalResearchProvider
    from production.story_planner import StoryPlanner, LocalStoryPlannerProvider
    from production.script_service import ScriptEngine, LocalScriptProvider
    monkeypatch.setattr(module, 'research_agent', ResearchAgent(provider=LocalResearchProvider()))
    monkeypatch.setattr(module, 'story_planner', StoryPlanner(provider=LocalStoryPlannerProvider()))
    monkeypatch.setattr(module, 'script_engine', ScriptEngine(provider=LocalScriptProvider()))
    voice = TTSService(provider=DeterministicMockTTSProvider())
    voice.synthesize_script = AsyncMock(wraps=voice.synthesize_script)
    monkeypatch.setattr(module, 'tts_service', voice)
    renderer = RenderHandoffEngine(exports_dir=tmp_path / 'exports')
    renderer.render = Mock(wraps=renderer.render)
    monkeypatch.setattr(module, 'render_handoff', renderer)
    fixture = tmp_path / 'fixture.mp4'
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), '-y', '-f', 'lavfi', '-i',
        'testsrc2=s=160x90:d=2', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(fixture)],
        check=True, capture_output=True, timeout=30)
    async def resolve(visual_plan, **kwargs):
        return AssetResolutionResult(run_id=kwargs['run_id'], resolutions=[
            SceneAssetResolution(scene_id=intent.scene_id, shot_order=intent.shot_order, intent_id=intent.id,
                selected_candidate=AssetCandidate(asset_id='encoded-test', source_id='fixture', provider='fixture',
                    duration_sec=2, end_sec=2, media_url=str(fixture), renderable=True, rights_state=RightsState.OWNED))
            for intent in visual_plan.intents])
    resolver = AsyncMock(side_effect=resolve)
    monkeypatch.setattr(module.asset_resolver, 'resolve_visual_plan', resolver)
    return module.orchestrator, voice, renderer, resolver
