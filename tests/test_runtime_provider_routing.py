"""Exercise real adapters against SDK-shaped offline responses, never live APIs."""
import asyncio
import importlib
import json
import math
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from google import genai
from google.genai import types

from production import credential_resolver as credentials
from production.contracts import AutoVideoRequest, SourceAssetRecord, SourceSceneRecord
from production.provider_routing import capture_provider_events
from production.tenant_scope import production_scope

ORG_A, ORG_B = str(uuid.uuid4()), str(uuid.uuid4())


@pytest.fixture(autouse=True)
def isolate_budget_boundary_for_adapter_unit_tests(monkeypatch):
    # These SDK-shaped mocks verify credential/model/provenance routing. The
    # actual budget adapter + real PostgreSQL are covered in test_provider_spend.
    import production.gemini_budget as budgets
    monkeypatch.setattr(budgets, 'BudgetedGeminiClient', lambda client: client)


@pytest.fixture
def vault(monkeypatch):
    state = {}
    credentials.clear_credential_cache()
    monkeypatch.setenv('GEMINI_API_KEY', 'platform-test-only')
    monkeypatch.setattr(credentials, '_resolve_from_db', lambda provider, org: list(state.get((provider, org), [])))
    yield state
    credentials.clear_credential_cache()


def text_operation(role):
    from production.research_service import ResearchAgent, LocalResearchProvider
    from production.story_planner import StoryPlanner, LocalStoryPlannerProvider
    from production.script_service import ScriptEngine, LocalScriptProvider
    from production.visual_planner import VisualPlanner, LocalVisualPlannerProvider
    facts = LocalResearchProvider().extract_fact_pack('Wood craft process')
    story = LocalStoryPlannerProvider().plan_story(facts)
    script = LocalScriptProvider().generate_script(story, facts)
    if role == 'research':
        service = ResearchAgent()
        return service, lambda: service.generate_fact_pack('Wood craft process'), facts.model_dump(mode='json')
    if role == 'story':
        service = StoryPlanner()
        return service, lambda: service.generate_story_plan(facts), story.model_dump(mode='json')
    if role == 'script':
        service = ScriptEngine()
        return service, lambda: service.generate_script_plan(story, facts), script.model_dump(mode='json')
    service = VisualPlanner()
    plan = LocalVisualPlannerProvider().plan_visuals(script, story, facts)
    return service, lambda: service.generate_visual_plan(script, story, facts), plan.model_dump(mode='json')


@pytest.mark.parametrize('role', ['research', 'story', 'script', 'visual_planner'])
def test_long_lived_service_sees_add_rotate_disable_and_other_tenant(vault, monkeypatch, role):
    service, invoke, payload = text_operation(role)  # Created before tenant credentials exist.
    clients = []
    def create(**kwargs):
        client = Mock()
        client.models.generate_content.return_value.text = json.dumps(payload)
        clients.append((kwargs, client))
        return client
    monkeypatch.setattr(genai, 'Client', create)
    with production_scope(ORG_A), capture_provider_events() as unavailable:
        invoke()
    assert clients == []
    assert unavailable[-1]['fallback_reason'] == 'CREDENTIAL_UNAVAILABLE'
    vault['gemini', ORG_A] = ['tenant-a-test']
    with production_scope(ORG_A), capture_provider_events() as cloud:
        invoke()
    assert clients[-1][0]['api_key'] == 'tenant-a-test'
    assert cloud[-1]['provider'].startswith('Gemini')
    assert cloud[-1]['outcome'] == 'RETURNED' and cloud[-1]['fallback_reason'] is None
    with production_scope(ORG_B):
        invoke()
    assert len(clients) == 1
    vault['gemini', ORG_B] = ['tenant-b-test']
    with production_scope(ORG_B):
        invoke()
    vault['gemini', ORG_A] = ['rotated-a-test']
    with production_scope(ORG_A):
        invoke()
    vault['gemini', ORG_A] = []
    with production_scope(ORG_A), capture_provider_events() as disabled:
        invoke()
    assert [kwargs['api_key'] for kwargs, _ in clients] == ['tenant-a-test', 'tenant-b-test', 'rotated-a-test']
    assert disabled[-1]['fallback_reason'] == 'CREDENTIAL_UNAVAILABLE'
    for kwargs, client in clients:
        assert kwargs['http_options'].timeout == 30_000
        assert kwargs['http_options'].retry_options.attempts == 1
        assert kwargs['enterprise'] is False
        client.close.assert_called_once()
        config = client.models.generate_content.call_args.kwargs['config']
        assert config['response_mime_type'] == 'application/json'
        assert config['max_output_tokens'] == 8192
        assert config['thinking_config']['thinking_level'] == 'low'


def test_same_service_handles_concurrent_tenants_and_records_separate_failures(vault, monkeypatch):
    vault['gemini', ORG_A], vault['gemini', ORG_B] = ['a-test'], ['b-test']
    service, invoke, payload = text_operation('research')
    def create(**kwargs):
        client = Mock()
        if kwargs['api_key'] == 'a-test':
            client.models.generate_content.side_effect = RuntimeError('a-test secret must not enter the trace')
        else:
            client.models.generate_content.return_value.text = json.dumps(payload)
        return client
    monkeypatch.setattr(genai, 'Client', create)
    def call(org):
        with production_scope(org), capture_provider_events() as events:
            result = invoke()
            assert result.external_verification_performed is False
            return events
    with ThreadPoolExecutor(2) as pool:
        first, second = list(pool.map(call, [ORG_A, ORG_B]))
    assert [event['outcome'] for event in first] == ['FAILED', 'RETURNED']
    assert first[-1]['fallback_reason'] == 'PROVIDER_ERROR'
    assert len(second) == 1 and second[0]['provider'] == 'GeminiResearchProvider'
    assert 'a-test' not in json.dumps(first)


def test_role_model_and_token_policy_are_read_at_operation_time(vault, monkeypatch):
    from production.config_loader import config_loader
    service, invoke, payload = text_operation('story')
    routing = {'gemini': {'text_model': 'gemini-3.8-flash'},
        'routes': {'story_planner': {'model': 'gemini-3.5-flash-lite', 'max_output_tokens': 2048}}}
    monkeypatch.setitem(config_loader._configs, 'model_routing', routing)
    vault['gemini', ORG_A] = ['a-test']
    client = Mock()
    client.models.generate_content.return_value.text = json.dumps(payload)
    monkeypatch.setattr(genai, 'Client', Mock(return_value=client))
    with production_scope(ORG_A), capture_provider_events() as events:
        invoke()
    call = client.models.generate_content.call_args.kwargs
    assert call['model'] == 'gemini-3.5-flash-lite'
    assert call['config']['max_output_tokens'] == 2048
    assert 'thinking_config' not in call['config']
    assert events[-1]['model_requested'] == 'gemini-3.5-flash-lite'


def test_provider_evidence_is_persisted_in_stage_without_certifying_research(vault, monkeypatch, tmp_path):
    from production.research_service import ResearchAgent, LocalResearchProvider
    from production.story_planner import StoryPlanner, LocalStoryPlannerProvider
    module = importlib.import_module('production.orchestrator')
    repository = importlib.import_module('production.repositories.run_repository')
    monkeypatch.setattr(repository, 'STORAGE_DIR', tmp_path)
    monkeypatch.setattr(type(repository.run_repository), '_runs', {})
    monkeypatch.setattr(module, 'research_agent', ResearchAgent())
    monkeypatch.setattr(module, 'story_planner', StoryPlanner(provider=LocalStoryPlannerProvider()))
    payload = LocalResearchProvider().extract_fact_pack('Wood craft').model_dump(mode='json')
    payload['external_verification_performed'] = True  # Model output has no authority.
    client = Mock()
    client.models.generate_content.return_value.text = json.dumps(payload)
    monkeypatch.setattr(genai, 'Client', Mock(return_value=client))
    vault['gemini', ORG_A] = ['tenant-test']
    with production_scope(ORG_A):
        run = module.orchestrator.create_run(AutoVideoRequest(request_id='test', instruction='Wood craft'))
        asyncio.run(module.orchestrator._run_stage_idempotent(run.id, 'research_story', {'topic': 'Wood craft'}, 55))
        repository.run_repository._runs.clear()
        result = repository.run_repository.get(run.id)
        stage = next(s for s in result.stages if s.stage_name == 'research_story')
        assert stage.provider_events[0]['provider'] == 'GeminiResearchProvider'
        assert stage.provider_events[0]['outcome'] == 'RETURNED'
        assert result.fact_pack.external_verification_performed is False
        assert result.full_live_e2e is False
        assert 'tenant-test' not in result.model_dump_json()


def test_embedding_sdk_response_shape_dimensions_and_no_cross_model_fallback(monkeypatch):
    from production.embedding_service import GeminiEmbeddingProvider
    client = Mock()
    client.models.embed_content.return_value = types.EmbedContentResponse(
        embeddings=[types.ContentEmbedding(values=[.1, .2, .3, .4])])
    constructor = Mock(return_value=client)
    monkeypatch.setattr(genai, 'Client', constructor)
    provider = GeminiEmbeddingProvider(api_key='offline-test', dimensions=4)
    assert provider.embed_batch(['first', 'second']) == [[.1, .2, .3, .4], [.1, .2, .3, .4]]
    assert client.models.embed_content.call_count == 2
    assert all(call.kwargs['config'].output_dimensionality == 4 for call in client.models.embed_content.call_args_list)
    client.close.assert_called_once()
    client.reset_mock()
    client.models.embed_content.side_effect = RuntimeError('quota exceeded')
    with pytest.raises(ValueError, match='Gemini embedding failed'):
        provider.embed_text('third')
    assert client.models.embed_content.call_count == 1
    assert client.models.embed_content.call_args.kwargs['model'] == 'gemini-embedding-2'
    client.close.assert_called_once()


@pytest.mark.parametrize('vector', [[], [1., 2.], [0., 0., 0., 0.], [math.nan, 1., 2., 3.]])
def test_embedding_rejects_incorrect_or_nonfinite_vectors(monkeypatch, vector):
    from production.embedding_service import GeminiEmbeddingProvider
    client = Mock()
    client.models.embed_content.return_value = types.EmbedContentResponse(embeddings=[types.ContentEmbedding(values=vector)])
    monkeypatch.setattr(genai, 'Client', Mock(return_value=client))
    with pytest.raises(ValueError, match='Gemini embedding failed'):
        GeminiEmbeddingProvider(api_key='offline-test', dimensions=4).embed_text('text')
    client.close.assert_called_once()


def test_embedding_service_routes_at_call_time_and_stores_actual_model(vault, monkeypatch, tmp_path):
    from production.embedding_service import EmbeddingService
    from production.repositories.source_repository import DevelopmentBruteForceRepository
    service = EmbeddingService()
    service.embedding_repo = DevelopmentBruteForceRepository(tmp_path)
    client = Mock()
    client.models.embed_content.return_value = types.EmbedContentResponse(embeddings=[types.ContentEmbedding(values=[.1] * 768)])
    constructor = Mock(return_value=client)
    monkeypatch.setattr(genai, 'Client', constructor)
    scene = SourceSceneRecord(id='scene', source_id='source', fingerprint='test', start_sec=0, end_sec=1, duration_sec=1)
    with production_scope(ORG_A):
        assert len(service.index_scene_embedding(scene)) == 256
    vault['gemini', ORG_A] = ['a-test']
    with production_scope(ORG_A):
        assert len(service.index_scene_embedding(scene)) == 768
    assert constructor.call_args.kwargs['api_key'] == 'a-test'
    assert service.embedding_repo.get_embedding('scene', provider='gemini', model='gemini-embedding-2', dimensions=768)
    client.models.embed_content.side_effect = RuntimeError('quota')
    with production_scope(ORG_A), capture_provider_events() as events:
        assert len(service.index_scene_embedding(scene)) == 256
    assert events[-1]['provider'] == 'HashedLexicalEmbeddingProvider'
    assert events[-1]['fallback_reason'] == 'LEXICAL_FALLBACK'


def test_candidate_embedding_failure_downgrades_whole_search_without_mixing_model_spaces(vault, monkeypatch):
    from production.embedding_service import EmbeddingService
    service = EmbeddingService()
    class Cloud:
        provider_name, model_name, dimensions = 'gemini', 'cloud-fixture', 4
        retrieval_mode = 'CLOUD_SEMANTIC'
        def embed_text(self, text):
            if text.startswith('location:') or 'workshop' in text:
                raise RuntimeError('candidate call failed')
            return [.1, .2, .3, .4]
    service.primary_provider = Cloud()
    scene = SourceSceneRecord(id='scene', source_id='source', fingerprint='test', start_sec=0, end_sec=1,
        duration_sec=1, description='workshop', technical_quality_score=.8)
    service.scene_repo = SimpleNamespace(list_candidates=lambda *a, **k: [scene])
    service.source_repo = SimpleNamespace(get=lambda _: SourceAssetRecord(id='source', fingerprint='source-test'))
    service.embedding_repo = Mock()
    service.embedding_repo.get_embedding.return_value = None
    def search(**kwargs):
        assert kwargs['provider'] == 'local'
        assert kwargs['model'] == 'hashed-lexical-v1'
        assert len(kwargs['query_vector']) == kwargs['dimensions'] == 256
        return [('scene', .8)]
    service.embedding_repo.search_similar.side_effect = search
    with capture_provider_events() as events:
        results = service.search_scenes('wood')
    assert results and str(getattr(results[0].retrieval_mode, 'value', results[0].retrieval_mode)) == 'LEXICAL_FALLBACK'
    assert any(event['fallback_reason'] == 'CANDIDATE_EMBEDDING_FAILED' for event in events)
    assert all(call.kwargs['provider'] == 'local' for call in service.embedding_repo.save_embedding.call_args_list)


def test_missing_model_uses_alternate_namespace_and_never_mislabels_vector(vault, monkeypatch, tmp_path):
    from production.embedding_service import EmbeddingService
    from production.repositories.source_repository import DevelopmentBruteForceRepository
    service = EmbeddingService()
    service.embedding_repo = DevelopmentBruteForceRepository(tmp_path)
    class ModelNotFound(RuntimeError):
        code = 404
    def embed(**kwargs):
        if kwargs['model'] == 'gemini-embedding-2':
            raise ModelNotFound('offline model unavailable')
        return types.EmbedContentResponse(embeddings=[types.ContentEmbedding(values=[.1] * 768)])
    client = Mock()
    client.models.embed_content.side_effect = embed
    monkeypatch.setattr(genai, 'Client', Mock(return_value=client))
    vault['gemini', ORG_A] = ['a-test']
    scene = SourceSceneRecord(id='scene', source_id='source', fingerprint='test', start_sec=0, end_sec=1, duration_sec=1)
    with production_scope(ORG_A), capture_provider_events() as events:
        assert len(service.index_scene_embedding(scene)) == 768
    assert service.embedding_repo.get_embedding('scene', provider='gemini', model='gemini-embedding-001', dimensions=768)
    assert service.embedding_repo.get_embedding('scene', provider='gemini', model='gemini-embedding-2', dimensions=768) is None
    assert events[-1]['fallback_reason'] == 'MODEL_UNAVAILABLE'


def test_source_analysis_upgrades_heuristic_when_key_is_added_then_reuses_same_model(vault, monkeypatch, tmp_path):
    from PIL import Image
    from production import source_analyzer as module
    service = module.SourceAnalyzerService()
    frame = tmp_path / 'frame.jpg'
    Image.new('RGB', (32, 32), (100, 120, 140)).save(frame)
    scene = SourceSceneRecord(id='scene', source_id='source', fingerprint='test', start_sec=0, end_sec=1,
        duration_sec=1, keyframes=[str(frame)])
    service.scene_repo = SimpleNamespace(list_by_source=lambda _: [scene], save=lambda _: None)
    monkeypatch.setattr(module.AudioTranscriber, 'extract_and_transcribe', lambda _: [])
    client = Mock()
    client.models.generate_content.return_value.text = json.dumps({'description': 'wood craft', 'entities': [],
        'actions': [], 'location_context': 'workshop', 'shot_type': 'close_up', 'motion_score': .1, 'confidence': .5})
    constructor = Mock(return_value=client)
    monkeypatch.setattr(genai, 'Client', constructor)
    source = SourceAssetRecord(id='source', fingerprint='test')
    service.source_repo = SimpleNamespace(get=lambda _: source, save=lambda saved: setattr(source, 'metadata_json', saved.metadata_json))
    with production_scope(ORG_A):
        service.analyze_source_scenes(source)
    assert 'Heuristic' in source.metadata_json['_scene_analysis'][scene.id]['provider']
    assert scene.analysis_version == 'v1'
    vault['gemini', ORG_A] = ['a-test']
    with production_scope(ORG_A), capture_provider_events() as events:
        service.analyze_source_scenes(source)
        service.analyze_source_scenes(source)
    assert 'Gemini' in source.metadata_json['_scene_analysis'][scene.id]['provider']
    assert scene.analysis_version == 'v1'
    assert constructor.call_count == 1
    assert events[-1]['outcome'] == 'CACHED'
    Image.new('RGB', (32, 32), (200, 10, 10)).save(frame)
    with production_scope(ORG_A):
        service.analyze_source_scenes(source)
    assert constructor.call_count == 2  # Changed bytes at the same path are not cached evidence.
    assert scene.analysis_version == 'v1'
