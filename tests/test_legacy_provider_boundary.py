"""Legacy adapters: zero unscoped network; scoped text uses real PG holds."""
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock
from unittest.mock import patch

import pytest
from google import genai
from sqlalchemy import select
from sqlalchemy.orm import Session

from test_provider_spend import spend_engine, configure, sdk, ORG_A, ORG_B, MODEL
from test_remote_render_repository import remote_pg_engine
from app.infrastructure.models import ProviderSpendReservation
from production import credential_resolver, provider_routing
from production.blocking import run_blocking
from production.gemini_budget import provider_budget_execution
from production.spend_policy import BudgetGateError
from production.tenant_scope import production_scope
from worker.services.guarded_text_provider import WorkerProviderGateError
from worker.services.llm_service import LLMService
from worker.services.gemini_scenic_director_service import GeminiScenicDirectorService
from worker.services.visual_keyword_extractor import VisualKeywordExtractor


@pytest.fixture(autouse=True)
def no_unmanaged_network(monkeypatch):
    import requests
    blocked = Mock(side_effect=AssertionError('Unmanaged network forbidden'))
    monkeypatch.setattr(requests.sessions.Session, 'request', blocked)
    monkeypatch.setattr(genai, 'Client', Mock(side_effect=AssertionError('Unmanaged SDK forbidden')))
    credential_resolver.clear_credential_cache()
    yield blocked
    credential_resolver.clear_credential_cache()


def test_constructors_do_not_resolve_global_keys_or_create_clients(monkeypatch, no_unmanaged_network):
    lookup = Mock(side_effect=AssertionError('Constructor must not read credentials'))
    monkeypatch.setattr(credential_resolver, '_resolve_from_db', lookup)
    LLMService()
    VisualKeywordExtractor()
    GeminiScenicDirectorService()
    lookup.assert_not_called()
    genai.Client.assert_not_called()
    no_unmanaged_network.assert_not_called()


def test_deprecated_bootstrap_and_worker_hydration_cannot_collect_llm_keys(no_unmanaged_network):
    import os
    from worker.credential_fetcher import bootstrap_credentials_from_vault
    from worker.services.visionflow_provider_vault import hydrate_provider_environment
    with pytest.raises(WorkerProviderGateError, match='WORKER_PROVIDER_EXECUTION_REQUIRED'):
        bootstrap_credentials_from_vault()
    gateway = SimpleNamespace(resolve_provider_credentials=Mock(return_value=[]))
    with patch.dict(os.environ, {}, clear=True):
        hydrate_provider_environment(gateway)
        assert not any(name in os.environ for name in ('GEMINI_API_KEYS', 'GROQ_API_KEY', 'OPENROUTER_API_KEY'))
    requested = [call.args[0] for call in gateway.resolve_provider_credentials.call_args_list]
    assert not set(requested).intersection({'gemini', 'groq', 'openrouter'})
    no_unmanaged_network.assert_not_called()


@pytest.mark.parametrize('context', ['none', 'org_only', 'missing_actor'])
def test_missing_authoritative_context_blocks_before_key_lookup(monkeypatch, context):
    lookup = Mock(side_effect=AssertionError('No credential IO without context'))
    monkeypatch.setattr(credential_resolver, '_resolve_from_db', lookup)
    service = LLMService()
    with pytest.raises(WorkerProviderGateError) as failure:
        if context == 'none':
            service.call_gemini_direct('Unbound job')
        else:
            with production_scope(str(ORG_A), None if context == 'missing_actor' else 'worker-test'):
                service._call_gemini_with_fallback('Unbound job', lambda: 'fabricated answer')
    assert failure.value.code == ('WORKER_PROVIDER_EXECUTION_REQUIRED' if context == 'org_only' else 'WORKER_PROVIDER_ORGANIZATION_REQUIRED')
    lookup.assert_not_called()
    genai.Client.assert_not_called()


@pytest.fixture
def guarded_sdk(spend_engine, monkeypatch):
    configure(spend_engine)
    raw = sdk()
    factory = Mock(return_value=raw)
    monkeypatch.setattr(genai, 'Client', factory)
    monkeypatch.setattr(credential_resolver, '_resolve_from_db', lambda provider, org:
        ['org-a-fixture-only'] if provider == 'gemini' and org == str(ORG_A) else [])
    monkeypatch.setattr(provider_routing, 'gemini_generation_config', lambda role, model:
        {'max_output_tokens': 128, 'response_mime_type': 'application/json'})
    return spend_engine, raw, factory


@pytest.mark.parametrize('adapter', ['llm', 'scenic', 'keywords', 'offload'])
def test_scoped_adapters_use_same_budget_and_receipt(guarded_sdk, adapter, no_unmanaged_network):
    engine, raw, _ = guarded_sdk
    response = {'llm': 'Actual SDK fixture text', 'offload': 'Offloaded SDK fixture text',
        'scenic': '{"scenic_keywords":["misty forest"],"visual_story":"Fixture direction"}',
        'keywords': '["misty forest", "ocean sunset"]'}[adapter]
    raw.models.generate_content.return_value.text = response
    with production_scope(str(ORG_A), 'worker-test'), provider_budget_execution('authoritative-fixture', 2, 'worker_text', 'attempt-1'):
        if adapter == 'llm':
            assert LLMService().call_gemini_direct('Fixture prompt') == response
        elif adapter == 'offload':
            assert asyncio.run(run_blocking(LLMService().call_gemini_direct, 'Fixture prompt')) == response
        elif adapter == 'scenic':
            result = GeminiScenicDirectorService().suggest_scenic_plan('Title', 'Artist', [], {}, 'COZY_CHILL')
            assert result['scenic_director_source'] == 'gemini' and result['scenic_director_model'] == MODEL
        else:
            assert VisualKeywordExtractor().extract_keywords('Forest scene') == ['misty forest', 'ocean sunset']
    with Session(engine) as db:
        record = db.scalar(select(ProviderSpendReservation))
        assert record.state == 'SETTLED_ESTIMATE' and record.estimated_micro_usd == 60
        assert record.organization_id == ORG_A
        assert record.execution == {'run_id': 'authoritative-fixture', 'revision': 2, 'stage': 'worker_text', 'attempt_id': 'attempt-1'}
    raw.models.generate_content.assert_called_once()
    raw.close.assert_called_once()
    no_unmanaged_network.assert_not_called()


def test_reused_service_cannot_inherit_previous_tenant_key(guarded_sdk, monkeypatch):
    engine, raw, factory = guarded_sdk
    monkeypatch.setenv('GEMINI_API_KEY', 'platform-fixture-not-for-tenant')
    service = LLMService()
    with production_scope(str(ORG_A), 'worker-a'), provider_budget_execution('a', 1, 'text', 'a1'):
        service.call_gemini_direct('A')
    with production_scope(str(ORG_B), 'worker-b'), provider_budget_execution('b', 1, 'text', 'b1'):
        with pytest.raises(WorkerProviderGateError, match='WORKER_PROVIDER_CREDENTIAL_REQUIRED'):
            service.call_gemini_direct('B')
    assert factory.call_count == raw.models.generate_content.call_count == 1


def test_timeout_keeps_hold_without_rotating_key_or_exposing_sdk_body(guarded_sdk, no_unmanaged_network):
    engine, raw, factory = guarded_sdk
    raw.models.generate_content.side_effect = TimeoutError('https://fixture.invalid/?key=do-not-expose')
    with production_scope(str(ORG_A), 'worker-test'), provider_budget_execution('timeout', 1, 'text', 'a1'):
        with pytest.raises(WorkerProviderGateError) as error:
            LLMService().call_gemini_direct('Fixture')
        assert str(error.value) == 'WORKER_PROVIDER_OUTCOME_UNRESOLVED'
        with pytest.raises(BudgetGateError, match='BUDGET_CONCURRENCY_EXHAUSTED'):
            LLMService().call_gemini_direct('No implicit retry')
    with Session(engine) as db:
        assert db.scalar(select(ProviderSpendReservation)).state == 'RECONCILIATION_REQUIRED'
    raw.models.generate_content.assert_called_once()
    assert factory.call_count == 2  # second client is local; generation is blocked
    no_unmanaged_network.assert_not_called()


def test_invalid_json_does_not_manufacture_required_creative_payload(guarded_sdk):
    from worker.services.model_router import ModelRouter
    engine, raw, _ = guarded_sdk
    raw.models.generate_content.return_value.text = 'This is not JSON'
    fallback = Mock(return_value={'script': 'Invented fallback script'})
    with production_scope(str(ORG_A), 'worker-test'), provider_budget_execution('invalid', 1, 'text', 'a1'):
        with pytest.raises(WorkerProviderGateError, match='WORKER_PROVIDER_RESPONSE_INVALID'):
            ModelRouter().generate_json('Fixture prompt', fallback)
    fallback.assert_not_called()
    with Session(engine) as db:
        # Usage is known, so this remains a recorded estimate; content failure
        # does not mean the paid call was free or needs another provider call.
        assert db.scalar(select(ProviderSpendReservation)).state == 'SETTLED_ESTIMATE'


@pytest.mark.parametrize('provider', ['gemini_lyrics', 'groq_lyrics', 'viral_audio'])
def test_unsupported_audio_blocks_before_upload(tmp_path, provider, no_unmanaged_network):
    from worker.services.lyric_transcription_service import LyricTranscriptionService
    from worker.services.music_viral_segment_advisor import MusicViralSegmentAdvisor
    path = tmp_path / 'fixture.wav'
    path.write_bytes(b'Not uploaded')
    with pytest.raises(WorkerProviderGateError, match='WORKER_AUDIO_METER_REQUIRED'):
        if provider == 'viral_audio':
            MusicViralSegmentAdvisor().suggest_segment(str(path))
        else:
            service = LyricTranscriptionService()
            getattr(service, '_transcribe_with_gemini' if provider == 'gemini_lyrics' else '_transcribe_with_groq_whisper')(path)
    genai.Client.assert_not_called()
    no_unmanaged_network.assert_not_called()


def test_optional_local_hints_do_not_claim_gemini_execution(no_unmanaged_network):
    plan = GeminiScenicDirectorService().suggest_scenic_plan('Title', 'Artist', [], {}, 'SAD_RAIN')
    assert plan['scenic_director_source'] == 'fallback'
    assert plan['scenic_director_error'] == 'WORKER_PROVIDER_ORGANIZATION_REQUIRED'
    assert VisualKeywordExtractor().extract_keywords('misty forest')
    genai.Client.assert_not_called()
    no_unmanaged_network.assert_not_called()
