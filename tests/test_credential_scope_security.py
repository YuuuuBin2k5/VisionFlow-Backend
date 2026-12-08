"""Credential lookups cannot cross tenant/provider boundaries or self-fallback."""
import base64
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
import uuid

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services/control-plane'))
from production import credential_resolver as resolver
from production.tenant_scope import production_scope


@pytest.fixture(autouse=True)
def clean_cache():
    resolver.clear_credential_cache()
    yield
    resolver.clear_credential_cache()


def test_no_org_never_reads_database(monkeypatch):
    build = Mock(side_effect=AssertionError('No tenant means no DB access'))
    monkeypatch.setattr(resolver, '_build_fernet_ciphers', build)
    assert resolver._resolve_from_db('gemini') == []
    build.assert_not_called()


def test_scoped_lookup_never_uses_platform_environment_key(monkeypatch):
    org = str(uuid.uuid4())
    monkeypatch.setenv('GEMINI_API_KEY', 'platform-test-only')
    monkeypatch.setattr(resolver, '_resolve_from_db', lambda *a: [])
    assert resolver.get_provider_keys('gemini', org) == []
    assert resolver.get_provider_keys('gemini') == ['platform-test-only']


def test_singleton_research_client_uses_job_credential_and_denies_missing_tenant(monkeypatch):
    from google import genai
    from production.research_service import GeminiResearchProvider
    org_a, org_b = str(uuid.uuid4()), str(uuid.uuid4())
    monkeypatch.setattr(resolver, '_resolve_from_db', lambda provider, org: ['tenant-a-test'] if org == org_a else [])
    adapter = GeminiResearchProvider(api_key='platform-test-only')
    client = Mock(side_effect=RuntimeError('offline SDK sentinel'))
    monkeypatch.setattr(genai, 'Client', client)
    with production_scope(org_a):
        with pytest.raises(RuntimeError, match='offline SDK sentinel'):
            adapter.extract_fact_pack('test instruction')
    client.assert_called_once()
    assert client.call_args.kwargs['api_key'] == 'tenant-a-test'
    assert client.call_args.kwargs['http_options'].timeout == 30_000
    assert client.call_args.kwargs['http_options'].retry_options.attempts == 1
    client.reset_mock()
    with production_scope(org_b):
        with pytest.raises(ValueError, match='not configured'):
            adapter.extract_fact_pack('test instruction')
        with pytest.raises(ValueError, match='differs from execution scope'):
            resolver.get_provider_key('gemini', org_a)
    client.assert_not_called()


def test_singleton_stock_request_uses_current_tenant_header(monkeypatch, tmp_path):
    import asyncio
    from production import stock_pipeline
    org_a, org_b = str(uuid.uuid4()), str(uuid.uuid4())
    monkeypatch.setattr(resolver, '_resolve_from_db', lambda provider, org: [f'{provider}:{org}'])
    response = Mock(status_code=200, headers={}, content=b'{}')
    response.json.return_value = {'videos': []}
    get = Mock(return_value=response)
    monkeypatch.setattr(stock_pipeline.requests, 'get', get)
    monkeypatch.setattr(stock_pipeline, 'record_provider_quota', lambda *args: None)
    adapter = stock_pipeline.PexelsProvider(api_key='platform-test-only', cache=stock_pipeline.JsonTTLCache(tmp_path / 'cache.json'))
    async def search(org, query):
        with production_scope(org):
            await adapter.search(query)
    async def both():
        await asyncio.gather(search(org_a, 'first'), search(org_b, 'second'))
    asyncio.run(both())
    assert {call.kwargs['headers']['Authorization'] for call in get.call_args_list} == {f'pexels:{org_a}', f'pexels:{org_b}'}


def test_tenant_caches_do_not_mix_and_return_defensive_copies(monkeypatch):
    org_a, org_b = str(uuid.uuid4()), str(uuid.uuid4())
    monkeypatch.setattr(resolver, '_resolve_from_db', lambda provider, org: [f'test-{provider}-{org}'])
    first = resolver.get_provider_keys('gemini', org_a)
    first.clear()
    assert resolver.get_provider_keys('gemini', org_a) == [f'test-gemini-{org_a}']
    assert resolver.get_provider_keys('gemini', org_b) == [f'test-gemini-{org_b}']


def test_targeted_invalidation_clears_aliases_but_not_other_tenant(monkeypatch):
    org_a, org_b = str(uuid.uuid4()), str(uuid.uuid4())
    state = {org_a: ['old-a'], org_b: ['old-b']}
    lookup = Mock(side_effect=lambda provider, org: list(state[org]))
    monkeypatch.setattr(resolver, '_resolve_from_db', lookup)
    assert resolver.get_provider_keys('gemini', org_a) == ['old-a']
    assert resolver.get_provider_keys('google', org_a) == ['old-a']
    assert resolver.get_provider_keys('gemini', org_b) == ['old-b']
    state[org_a] = []
    resolver.clear_credential_cache('google', org_a)
    assert resolver.get_provider_keys('gemini', org_a) == []
    assert resolver.get_provider_keys('google', org_a) == []
    before = lookup.call_count
    assert resolver.get_provider_keys('gemini', org_b) == ['old-b']
    assert lookup.call_count == before


def test_inflight_old_lookup_cannot_repopulate_invalidated_cache(monkeypatch):
    org = str(uuid.uuid4())
    def old_lookup(provider, organization):
        resolver.clear_credential_cache(provider, organization)
        return ['old-inflight-test']
    monkeypatch.setattr(resolver, '_resolve_from_db', old_lookup)
    assert resolver.get_provider_keys('gemini', org) == ['old-inflight-test']  # Already in-flight caller.
    monkeypatch.setattr(resolver, '_resolve_from_db', lambda *a: [])
    assert resolver.get_provider_keys('gemini', org) == []


def test_invalid_scope_rejected_before_lookup(monkeypatch):
    lookup = Mock()
    monkeypatch.setattr(resolver, '_resolve_from_db', lookup)
    with pytest.raises(ValueError, match='organization UUID'):
        resolver.get_provider_keys('gemini', 'not-an-organization')
    lookup.assert_not_called()


def test_no_configured_encryption_key_means_no_default_cipher(monkeypatch):
    monkeypatch.delenv('VISIONFLOW_CREDENTIAL_ENCRYPTION_KEY', raising=False)
    assert resolver._build_fernet_ciphers() == []


@pytest.mark.parametrize('provider,aliases', [('gemini', ['gemini', 'google']), ('pexels', ['pexels'])])
def test_primary_query_binds_org_and_provider(monkeypatch, provider, aliases):
    from app.infrastructure import database
    monkeypatch.setenv('VISIONFLOW_USE_DEV_REPOSITORIES', '0')
    org = str(uuid.uuid4())
    monkeypatch.setenv('VISIONFLOW_CREDENTIAL_ENCRYPTION_KEY', base64.urlsafe_b64encode(b't' * 32).decode())
    cipher = resolver._build_fernet_ciphers()[0]
    encrypted = cipher.encrypt(b'tenant-test-only').decode()
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.execute.return_value.fetchall.return_value = [(encrypted,)]
    engine = SimpleNamespace(connect=lambda: connection)
    monkeypatch.setattr(database, 'get_engine', lambda: engine)
    assert resolver._resolve_from_db(provider, org) == ['tenant-test-only']
    query, params = connection.execute.call_args.args
    assert 'organization_id = :org_id' in str(query)
    assert params == {'providers': aliases, 'org_id': org}


@pytest.mark.parametrize('provider,aliases', [('gemini', ['gemini', 'google']), ('pexels', ['pexels'])])
@pytest.mark.parametrize('driver', ['psycopg2', 'psycopg'])
def test_direct_fallback_uses_requested_provider_and_org(monkeypatch, provider, aliases, driver):
    from app.infrastructure import database
    monkeypatch.setenv('VISIONFLOW_USE_DEV_REPOSITORIES', '0')
    monkeypatch.setenv('DATABASE_URL', 'postgresql://test:test@localhost/test')
    monkeypatch.setenv('VISIONFLOW_CREDENTIAL_ENCRYPTION_KEY', base64.urlsafe_b64encode(b't' * 32).decode())
    monkeypatch.setattr(database, 'get_engine', Mock(side_effect=RuntimeError('SQLAlchemy unavailable')))
    org = str(uuid.uuid4())
    cipher = resolver._build_fernet_ciphers()[0]
    cursor = MagicMock()
    cursor.__enter__.return_value = cursor
    cursor.fetchall.return_value = [(cipher.encrypt(b'provider-test-only').decode(),)]
    connection = MagicMock()
    connection.cursor.return_value = cursor
    connect = Mock(return_value=connection)
    if driver == 'psycopg2':
        monkeypatch.setitem(sys.modules, 'psycopg2', SimpleNamespace(connect=connect))
    else:
        import psycopg
        monkeypatch.setitem(sys.modules, 'psycopg2', None)
        monkeypatch.setattr(psycopg, 'connect', connect)
    assert resolver._resolve_from_db(provider, org) == ['provider-test-only']
    query, params = cursor.execute.call_args.args
    assert 'organization_id = %s' in query
    assert params == (aliases, org)
    assert connect.call_args.kwargs['connect_timeout'] == 5
    connection.close.assert_called_once()
