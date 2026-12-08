"""Tenant/permission/media checks through actual FastAPI production routes."""
import asyncio
import importlib
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock
import uuid

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services/control-plane'))
from app import production_access
from app.core.oidc import VerifiedIdentity
from app.domain.authorization import OrganizationRole
from app.infrastructure.database import get_session
from app.routers.auth import require_identity
from production import production_controller as controller, remote_render
from production.contracts import AutoVideoRequest, ProductionRun, RenderArtifact, SourceAssetRecord, SourceSceneRecord, SceneSearchFilter
run_module = importlib.import_module('production.repositories.run_repository')
sources = importlib.import_module('production.repositories.source_repository')
from production.tenant_scope import current_scope, production_scope, upload_root

ORG_A, ORG_B = str(uuid.uuid4()), str(uuid.uuid4())


@pytest.fixture
def boundary(tmp_path, monkeypatch):
    monkeypatch.setattr(run_module, 'STORAGE_DIR', tmp_path / 'runs')
    run_module.STORAGE_DIR.mkdir()
    monkeypatch.setattr(run_module.run_repository, '_runs', {})
    monkeypatch.setattr(sources, 'source_repository', sources.DevelopmentSourceRepository(tmp_path / 'sources'))
    monkeypatch.setattr(sources, 'scene_repository', sources.DevelopmentSceneRepository(tmp_path / 'scenes'))
    monkeypatch.setattr(sources, 'embedding_repository', sources.DevelopmentBruteForceRepository(tmp_path / 'embeddings'))
    monkeypatch.setenv('VISIONFLOW_UPLOADS_DIR', str(tmp_path / 'uploads'))
    monkeypatch.setenv('VISIONFLOW_CHANNEL_PROFILES_DIR', str(tmp_path / 'profiles'))
    monkeypatch.setattr(remote_render, 'remote_render_enabled', lambda: False)
    monkeypatch.setattr(remote_render, 'load_remote_run', lambda *args, **kwargs: None)
    membership = SimpleNamespace(find_role=lambda subject, org: {
        ('editor-a', ORG_A): OrganizationRole.ADMINISTRATOR,
        ('editor-b', ORG_B): OrganizationRole.ADMINISTRATOR,
        ('viewer-a', ORG_A): OrganizationRole.VIEWER,
        ('reviewer-a', ORG_A): OrganizationRole.REVIEWER,
    }.get((subject, str(org))))
    monkeypatch.setattr(production_access, 'SqlAlchemyOrganizationMembershipRepository', lambda _: membership)
    app = FastAPI()
    app.include_router(controller.router, prefix='/api/v1', dependencies=[Depends(production_access.require_production_access)])
    app.include_router(controller.auto_production_router, prefix='/api/v1', dependencies=[Depends(production_access.require_production_access)])
    app.dependency_overrides[get_session] = lambda: None
    def login(subject='editor-a'):
        app.dependency_overrides[require_identity] = lambda: VerifiedIdentity(subject=subject, email=None, display_name=None)
    return app, TestClient(app), login


def make_run(org, identifier, path=None):
    with production_scope(org):
        run = ProductionRun(id=identifier, request=AutoVideoRequest(request_id=identifier, instruction='test'))
        if path:
            run.render_artifact = RenderArtifact(run_id=identifier, output_path_ref='private.mp4', duration_seconds=1,
                internal_file_path=str(path))
        return run_module.run_repository.create(run)


@pytest.mark.parametrize('path,method', [('/production/runs', 'get'), ('/auto-production/runs', 'get'),
    ('/production/runs/unknown/video', 'get'), ('/production/runs/unknown/cancel', 'post'),
    ('/production/sources/upload', 'post')])
def test_anonymous_routes_deny_access(boundary, path, method):
    _, client, _ = boundary
    assert getattr(client, method)('/api/v1' + path).status_code == 401


def test_all_operations_advertise_bearer_auth(boundary):
    app, _, _ = boundary
    operations = [op for item in app.openapi()['paths'].values() for method, op in item.items()
                  if method in ('get', 'post', 'put', 'patch', 'delete')]
    assert len(operations) >= 94
    assert all(op.get('security') for op in operations)


def test_runs_are_filtered_before_limit_and_missing_ownership_denied(boundary):
    _, client, login = boundary
    make_run(ORG_A, 'run_a')
    make_run(ORG_B, 'run_b')
    run_module.run_repository.create(ProductionRun(id='legacy', request=AutoVideoRequest(request_id='legacy', instruction='test')))
    login()
    headers = {'X-Organization-ID': ORG_A}
    result = client.get('/api/v1/production/runs?limit=1', headers=headers)
    assert result.status_code == 200
    assert [r['id'] for r in result.json()] == ['run_a']
    for identifier in ('run_b', 'legacy'):
        assert client.get(f'/api/v1/production/runs/{identifier}', headers=headers).status_code == 404
    assert client.get('/api/v1/production/runs', headers={'X-Organization-ID': ORG_B}).status_code == 403
    assert client.get('/api/v1/production/runs').status_code == 422


def test_foreign_remote_snapshot_is_not_a_backdoor(boundary, monkeypatch):
    _, client, login = boundary
    foreign = make_run(ORG_B, 'remote_b')
    monkeypatch.setattr(remote_render, 'load_remote_run', lambda *args, **kwargs: foreign)
    login()
    assert client.get('/api/v1/production/runs/remote_b', headers={'X-Organization-ID': ORG_A}).status_code == 404


def test_media_stream_requires_identity_and_ownership(boundary, tmp_path):
    _, client, login = boundary
    media = tmp_path / 'private.mp4'
    media.write_bytes(b'unit media fixture')
    make_run(ORG_A, 'video_a', media)
    login('editor-b')
    assert client.get('/api/v1/production/runs/video_a/video', headers={'X-Organization-ID': ORG_B}).status_code == 404
    login('editor-a')
    response = client.get('/api/v1/production/runs/video_a/video', headers={'X-Organization-ID': ORG_A})
    assert response.status_code == 200 and response.content == media.read_bytes()


def test_thumbnail_cannot_escape_owned_run_directory(boundary, tmp_path, monkeypatch):
    from production import thumbnail_generator
    from urllib.parse import quote
    monkeypatch.setattr(thumbnail_generator, 'THUMBNAIL_LOCAL_DIR', tmp_path / 'thumbs')
    for org, run_id in ((ORG_A, 'thumb_a'), (ORG_B, 'thumb_b')):
        make_run(org, run_id)
        directory = tmp_path / 'thumbs' / run_id
        directory.mkdir(parents=True)
        (directory / 'private.jpg').write_bytes(f'test thumbnail {run_id}'.encode())
    _, client, login = boundary
    login()
    headers = {'X-Organization-ID': ORG_A}
    own = client.get('/api/v1/production/runs/thumb_a/thumbnails/private.jpg', headers=headers)
    assert own.status_code == 200 and own.content == b'test thumbnail thumb_a'
    assert client.get('/api/v1/production/runs/thumb_b/thumbnails/private.jpg', headers=headers).status_code == 404
    for filename in ('..\\thumb_b\\private.jpg', 'C:\\private.jpg', 'private.jpg:stream'):
        assert client.get('/api/v1/production/runs/thumb_a/thumbnails/' + quote(filename, safe=''), headers=headers).status_code == 404


def test_read_only_role_cannot_mutate_or_approve(boundary):
    _, client, login = boundary
    make_run(ORG_A, 'view_a')
    login('viewer-a')
    headers = {'X-Organization-ID': ORG_A}
    assert client.get('/api/v1/production/runs', headers=headers).status_code == 200
    assert client.post('/api/v1/production/runs/view_a/cancel', headers=headers).status_code == 403
    assert client.post('/api/v1/production/runs/view_a/review', headers=headers, json={'reviewer': 'fake'}).status_code == 403
    assert client.post('/api/v1/production/runs/view_a/technical-recheck', headers=headers, json={}).status_code == 403
    login('reviewer-a')
    assert client.post('/api/v1/production/runs/view_a/cancel', headers=headers).status_code == 403


def test_sources_scenes_and_vectors_cannot_cross_scope(boundary):
    source_repo, scene_repo, vector_repo = sources.get_source_repository(), sources.get_scene_repository(), sources.get_embedding_repository()
    for org, suffix in ((ORG_A, 'a'), (ORG_B, 'b')):
        with production_scope(org):
            source_repo.save(SourceAssetRecord(id=f'source_{suffix}', fingerprint=f'fp_{suffix}'))
            scene_repo.save(SourceSceneRecord(id=f'scene_{suffix}', source_id=f'source_{suffix}',
                start_sec=0, end_sec=1, duration_sec=1, fingerprint=f'fp_scene_{suffix}'))
            vector_repo.save_embedding(f'scene_{suffix}', [1., 0.], 'test', 'model', provider='local', dimensions=2)
    with production_scope(ORG_A):
        assert source_repo.get('source_b') is None
        assert scene_repo.get('scene_b') is None
        assert [s.id for s in scene_repo.list_candidates(SceneSearchFilter(), limit=1)] == ['scene_a']
        assert vector_repo.search_similar([1., 0.], 'local', 'model', 2, candidate_scene_ids=['scene_b']) == []
        assert source_repo.delete('source_b') is False
    _, client, login = boundary
    login()
    assert client.get('/api/v1/production/sources/source_b', headers={'X-Organization-ID': ORG_A}).status_code == 404
    assert client.get('/api/v1/production/scenes/scene_b', headers={'X-Organization-ID': ORG_A}).status_code == 404


def test_upload_and_local_ingest_cannot_read_other_tenant(boundary):
    _, client, login = boundary
    login()
    headers = {'X-Organization-ID': ORG_A}
    result = client.post('/api/v1/production/sources/upload', headers=headers, files={'file': ('sample.mp4', b'test bytes', 'video/mp4')})
    assert result.status_code == 200
    descriptor = result.json()
    assert ORG_A in descriptor['file_ref']
    login('editor-b')
    foreign_headers = {'X-Organization-ID': ORG_B}
    assert client.delete('/api/v1/production/sources/upload/' + descriptor['source_id'], headers=foreign_headers).status_code == 404
    assert client.post('/api/v1/production/sources/ingest', headers=foreign_headers,
        json={'file_ref': descriptor['file_ref']}).status_code == 422


def test_background_run_restores_persisted_scope(boundary, monkeypatch):
    from production.orchestrator import ProductionOrchestrator
    make_run(ORG_A, 'background')
    executor = ProductionOrchestrator()
    observed = []
    async def execute(_): observed.append(current_scope().organization_id)
    monkeypatch.setattr(executor, '_execute_pipeline', execute)
    async def start():
        await executor.start_run('background')
        await executor._active_tasks['background']
    asyncio.run(start())
    assert observed == [ORG_A]
    assert current_scope() is None


def test_resume_restores_scope_without_http_context(boundary, monkeypatch):
    from production.orchestrator import ProductionOrchestrator
    from production.contracts import ProductionStageRun
    from production.execution_intent import bind_execution_intent
    run = make_run(ORG_A, 'resume_owner')
    run.stages.append(ProductionStageRun(id='resume-input', run_id=run.id, stage_name='input_normalization'))
    bind_execution_intent(run, ['input_normalization'])
    run_module.run_repository.update(run)
    observed = []
    executor = ProductionOrchestrator()
    async def execute(_, selected_stages=None): observed.append(current_scope().organization_id)
    monkeypatch.setattr(executor, '_execute_pipeline_scoped', execute)
    asyncio.run(executor.resume_run('resume_owner'))
    assert observed == [ORG_A]
    assert current_scope() is None


def test_review_actor_is_authenticated_subject_not_client_string(boundary, monkeypatch):
    _, client, login = boundary
    make_run(ORG_A, 'review_actor')
    login('reviewer-a')
    submit = Mock(side_effect=controller.HumanReviewError('offline review sentinel'))
    monkeypatch.setattr(controller.human_review_service, 'submit_review', submit)
    response = client.post('/api/v1/production/runs/review_actor/review', headers={'X-Organization-ID': ORG_A},
        json={'reviewer': 'spoofed-admin', 'decision': 'CHANGES_REQUESTED'})
    assert response.status_code == 400
    assert submit.call_args.kwargs['reviewer'] == 'reviewer-a'


def test_existing_run_cannot_be_reassigned_by_forged_snapshot(boundary):
    original = make_run(ORG_B, 'immutable_owner')
    forged = original.model_copy(deep=True, update={'organization_id': ORG_A})
    with production_scope(ORG_A):
        with pytest.raises(PermissionError):
            run_module.run_repository.create(forged)
        with pytest.raises(PermissionError):
            run_module.run_repository.update(forged)
        with pytest.raises(PermissionError):
            run_module.run_repository.clear_all()
    with production_scope(ORG_B):
        assert run_module.run_repository.get(original.id).organization_id == ORG_B


def test_identical_uploads_deduplicate_only_within_organization(boundary, tmp_path):
    import subprocess
    import imageio_ffmpeg
    from production.contracts import SourceInput, SourceKind
    from production.source_ingest import source_ingest_service
    fixture = tmp_path / 'encoded.mp4'
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), '-y', '-f', 'lavfi', '-i',
        'color=c=blue:s=160x90:d=0.3', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(fixture)],
        check=True, capture_output=True, timeout=30)
    records = []
    for org in (ORG_A, ORG_B):
        with production_scope(org):
            root = upload_root()
            root.mkdir(parents=True)
            path = root / 'same.mp4'
            path.write_bytes(fixture.read_bytes())
            record = source_ingest_service.ingest_source(SourceInput(source_id='upload', type=SourceKind.VIDEO, file_ref=str(path)))
            duplicate = source_ingest_service.ingest_source(SourceInput(source_id='duplicate', type=SourceKind.VIDEO, file_ref=str(path)))
            assert record.id == duplicate.id
            assert record.metadata_json['organization_id'] == org
            records.append(record)
    assert records[0].id != records[1].id
    assert records[0].fingerprint != records[1].fingerprint


def test_singleton_library_feedback_and_profile_remain_private(boundary, tmp_path):
    from production.asset_library import JsonAssetLibrary, AssetLibraryRecord
    from production.asset_feedback import RankingConfigStore, RankingConfigVersion, JsonlAssetFeedbackRepository
    from production.channel_profile import ChannelProfileRegistry
    library = JsonAssetLibrary(tmp_path / 'assets.json')
    configs = RankingConfigStore(tmp_path / 'configs.jsonl')
    feedback = JsonlAssetFeedbackRepository(tmp_path / 'feedback.jsonl')
    registry = ChannelProfileRegistry()
    with production_scope(ORG_A):
        library.save_record(AssetLibraryRecord(asset_key='private', provider='user', provider_asset_id='a',
            source_url='', download_url='', preview_url='', storage_ref='private-path'))
        configs.append(RankingConfigVersion(weights={'quality': 1}))
        feedback_path = feedback.path
        profile = registry.get_profile(None)
        profile.channel_name = 'private-tenant-a'
        registry.register_profile(profile)
    with production_scope(ORG_B):
        assert library.list_records() == []
        assert configs.list_versions() == []
        assert feedback.path != feedback_path
        assert feedback.list_events() == []
        assert registry.get_profile(None).channel_name != 'private-tenant-a'
    with production_scope(ORG_A):
        assert len(library.list_records()) == 1
        assert len(configs.list_versions()) == 1
        assert ChannelProfileRegistry().get_profile(None).channel_name == 'private-tenant-a'


def test_recommendation_cannot_cross_organization_or_channel(boundary, tmp_path):
    from production.pilot_learning import PilotLearningService
    from production.contracts import ChannelProfileRecommendation
    service = PilotLearningService(tmp_path / 'truth', tmp_path / 'recommendations')
    with production_scope(ORG_A):
        rec = ChannelProfileRecommendation(channel_id='channel_a', parameter='voice_rate', current_value=1, suggested_value=1.1)
        service._recommendation_file(rec.recommendation_id).write_text(rec.model_dump_json(), encoding='utf-8')
        with pytest.raises(ValueError, match='another channel'):
            service.apply_recommendation('channel_b', rec.recommendation_id, operator_id='editor-a')
        with pytest.raises(ValueError, match='Invalid recommendation ID'):
            service.reject_recommendation('..\\other\\secret')
    with production_scope(ORG_B):
        assert service.get_pending_recommendations() == []
        with pytest.raises(ValueError, match='not found'):
            service.apply_recommendation('channel_a', rec.recommendation_id, operator_id='editor-b')


def test_health_and_metrics_do_not_fabricate_success_or_leak_shared_storage(boundary, monkeypatch):
    _, client, login = boundary
    login()
    monkeypatch.setattr(controller, 'resolve_ffmpeg_exe', lambda: 'test-only-ffmpeg')
    monkeypatch.setattr(controller, 'resolve_ffprobe_exe', lambda: 'test-only-ffprobe')
    probe = Mock(return_value=SimpleNamespace(returncode=0, stdout='test tool version\n'))
    monkeypatch.setattr(controller.subprocess, 'run', probe)
    storage = Mock(side_effect=AssertionError('Must not expose platform storage to a tenant'))
    monkeypatch.setattr(controller.storage_lifecycle, 'get_storage_stats', storage)
    headers = {'X-Organization-ID': ORG_A}
    report = client.get('/api/v1/production/health', headers=headers).json()
    assert report['status'] == 'NOT_EVALUATED'
    assert report['components']['database']['connected'] is None
    assert report['components']['ffprobe']['check_status'] == 'PASS'
    assert probe.call_count == 2
    metrics = client.get('/api/v1/production/observability', headers=headers).json()
    assert metrics['storage']['check_status'] == 'NOT_EVALUATED'
    assert metrics['ready_rate_pct'] is None
    storage.assert_not_called()
