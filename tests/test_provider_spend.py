"""Real PostgreSQL money holds + offline SDK boundary, never real billing."""
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, func, inspect, text
from sqlalchemy.orm import Session

from test_remote_render_repository import remote_pg_engine
from app.infrastructure.models import Organization, ProviderSpendPolicy, ProviderSpendReservation, ProviderSpendAudit
from app.infrastructure.spend_repository import PostgresSpendRepository
from production.gemini_budget import BudgetedGeminiClient, provider_budget_execution
from production.spend_policy import BudgetGateError, ModelSpendAllowance
from production.tenant_scope import production_scope

ORG_A, ORG_B = uuid.uuid4(), uuid.uuid4()
MODEL = 'gemini-3.8-flash'


def allowance(**changes):
    return ModelSpendAllowance(**{'operation': 'generate_content', 'input_rate_micro_usd_per_million': 1_000_000,
        'output_rate_micro_usd_per_million': 2_000_000, 'max_input_tokens': 1000, 'max_output_tokens': 256,
        'max_request_bytes': 100_000, 'valid_until': datetime.now(timezone.utc) + timedelta(days=1),
        'pricing_source': 'https://example.test/fixture-ratecard', **changes})


@pytest.fixture
def spend_engine(remote_pg_engine, monkeypatch):
    # Only fake SDK clients are used by this fixture's callers. Production has
    # no default opt-in and cannot inherit this process-local monkeypatch.
    monkeypatch.setenv('VISIONFLOW_ENABLE_LIVE_GEMINI', '1')
    engine = remote_pg_engine
    Organization.metadata.create_all(engine, tables=[Organization.__table__, ProviderSpendPolicy.__table__,
        ProviderSpendReservation.__table__, ProviderSpendAudit.__table__])
    with Session(engine) as db:
        db.add_all([Organization(id=ORG_A, slug='budget-a', name='Budget A'), Organization(id=ORG_B, slug='budget-b', name='Budget B')])
        db.commit()
    import production.gemini_budget as budgets
    @contextmanager
    def repositories():
        with Session(engine, expire_on_commit=False) as db:
            yield PostgresSpendRepository(db)
    monkeypatch.setattr(budgets, 'budget_repository', repositories)
    return engine


def configure(engine, org=ORG_A, *, amount=100_000, max_inflight=1, enabled=True):
    with Session(engine) as db:
        repo = PostgresSpendRepository(db)
        prior = repo.summary(org)
        repo.configure(org, expected_version=prior.get('version', 0), limit_micro_usd=amount,
            max_inflight=max_inflight, enabled=enabled, allowances={MODEL: allowance()}, actor='test-admin')


def sdk():
    client = Mock()
    client.models.count_tokens.return_value.total_tokens = 10
    client.models.generate_content.return_value = SimpleNamespace(text='{}', usage_metadata=SimpleNamespace(
        prompt_token_count=10, candidates_token_count=20, thoughts_token_count=5, total_token_count=35,
        tool_use_prompt_token_count=0))
    return client


def invoke(client):
    return client.models.generate_content(model=MODEL, contents='Offline fixture', config={'max_output_tokens': 128})


def test_concurrent_reservations_cannot_overspend_or_duplicate_call(spend_engine):
    maximum = allowance().reservation_micro_usd
    configure(spend_engine, amount=maximum, max_inflight=2)
    barrier = Barrier(2)
    def reserve(index):
        with Session(spend_engine) as db:
            barrier.wait(timeout=5)
            try:
                return str(PostgresSpendRepository(db).reserve(ORG_A, MODEL, 'generate_content', f'call-{index}', {}).id)
            except BudgetGateError as error:
                assert error.code == 'BUDGET_EXHAUSTED'
                return None
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(reserve, range(2)))
    assert sum(item is not None for item in results) == 1
    with Session(spend_engine) as db:
        record = db.scalar(select(ProviderSpendReservation))
        with pytest.raises(BudgetGateError, match='ALREADY_RECORDED'):
            PostgresSpendRepository(db).reserve(ORG_A, MODEL, 'generate_content', record.call_key, {})
        assert db.scalar(select(func.count()).select_from(ProviderSpendReservation)) == 1


def test_two_executors_with_same_logical_call_dispatch_once(spend_engine):
    configure(spend_engine, max_inflight=2)
    raw = sdk()
    barrier = Barrier(2)

    def run():
        with production_scope(str(ORG_A)), provider_budget_execution(
                'legacy-run', 2, 'script', 'attempt-1', logical_call_id='command-1'):
            barrier.wait(timeout=5)
            try:
                invoke(BudgetedGeminiClient(raw))
                return 'sent'
            except BudgetGateError as error:
                return error.code

    with ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(lambda _: run(), range(2)))
    assert sorted(outcomes) == ['BUDGET_ATTEMPT_ALREADY_RECORDED', 'sent']
    raw.models.generate_content.assert_called_once()
    raw.models.count_tokens.assert_called_once()
    with Session(spend_engine) as db:
        rows = list(db.scalars(select(ProviderSpendReservation)))
        assert len(rows) == 1
        assert rows[0].execution['logical_call_id'] == 'command-1'


def test_logical_call_timeout_cannot_be_replayed_with_a_new_attempt(spend_engine):
    configure(spend_engine, max_inflight=2)
    raw = sdk()
    raw.models.generate_content.side_effect = TimeoutError('offline')
    with production_scope(str(ORG_A)):
        with provider_budget_execution('legacy-run', 2, 'script', 'a1', logical_call_id='command-2'):
            with pytest.raises(TimeoutError):
                invoke(BudgetedGeminiClient(raw))
        with provider_budget_execution('legacy-run', 2, 'script', 'a2', logical_call_id='command-2'):
            with pytest.raises(BudgetGateError, match='BUDGET_ATTEMPT_ALREADY_RECORDED'):
                invoke(BudgetedGeminiClient(raw))
    raw.models.generate_content.assert_called_once()
    with Session(spend_engine) as db:
        rows = list(db.scalars(select(ProviderSpendReservation)))
        assert len(rows) == 1
        assert rows[0].state == 'RECONCILIATION_REQUIRED'


def test_sdk_reserves_before_call_and_settles_thinking_as_estimate(spend_engine):
    configure(spend_engine)
    raw = sdk()
    def actual(**kwargs):
        with Session(spend_engine) as db:
            record = db.scalar(select(ProviderSpendReservation))
            assert record.state == 'DISPATCHED'
            assert record.execution == {'run_id': 'test-run', 'revision': 3, 'stage': 'research_story', 'attempt_id': 'test-attempt'}
        return SimpleNamespace(text='{}', usage_metadata=SimpleNamespace(prompt_token_count=10,
            candidates_token_count=20, thoughts_token_count=5, total_token_count=35, tool_use_prompt_token_count=0))
    raw.models.generate_content.side_effect = actual
    with production_scope(str(ORG_A)), provider_budget_execution('test-run', 3, 'research_story', 'test-attempt'):
        wrapped = BudgetedGeminiClient(raw)
        assert invoke(wrapped).text == '{}'
        wrapped.close()
    raw.close.assert_called_once()
    with Session(spend_engine) as db:
        summary = PostgresSpendRepository(db).summary(ORG_A)
        assert summary['held_micro_usd'] == 0 and summary['active_reservations'] == 0
        assert summary['estimated_spend_micro_usd'] == 60
        assert summary['actual_billed_micro_usd'] is None


@pytest.mark.parametrize('failure', ['timeout', 'missing_usage', 'invalid_usage'])
def test_unknown_outcome_retains_hold_and_blocks_next_call(spend_engine, failure):
    configure(spend_engine)
    raw = sdk()
    if failure == 'timeout':
        raw.models.generate_content.side_effect = TimeoutError('offline provider outcome unknown')
    else:
        raw.models.generate_content.return_value.usage_metadata = None if failure == 'missing_usage' else SimpleNamespace(prompt_token_count=1)
    with production_scope(str(ORG_A)):
        wrapped = BudgetedGeminiClient(raw)
        if failure == 'timeout':
            with pytest.raises(TimeoutError):
                invoke(wrapped)
        else:
            invoke(wrapped)
        with pytest.raises(BudgetGateError, match='CONCURRENCY_EXHAUSTED'):
            invoke(wrapped)
    assert raw.models.generate_content.call_count == 1
    spend_engine.dispose()  # Separate connection/session observes durable uncertainty.
    with Session(spend_engine) as db:
        repo = PostgresSpendRepository(db)
        record = db.scalar(select(ProviderSpendReservation))
        assert record.state == 'RECONCILIATION_REQUIRED' and record.estimated_micro_usd is None
        assert repo.summary(ORG_A)['held_micro_usd'] == allowance().reservation_micro_usd
        with pytest.raises(BudgetGateError):
            repo.transition(ORG_B, record.id, 'reconcile', estimate=0, actor='foreign', note='Test false foreign claim')
        db.rollback()
        repo.transition(ORG_A, record.id, 'reconcile', estimate=25, actor='test-admin', note='Offline provider report reviewed manually')
        assert repo.summary(ORG_A)['estimated_spend_micro_usd'] == 25
        assert repo.summary(ORG_A)['held_micro_usd'] == 0
        with pytest.raises(BudgetGateError):
            repo.transition(ORG_A, record.id, 'reconcile', estimate=0, actor='test-admin', note='Duplicate reconciliation must not refund twice')
        assert repo.summary(ORG_A)['estimated_spend_micro_usd'] == 25


@pytest.mark.parametrize('case', ['missing_policy', 'too_many_tokens', 'preflight_error', 'unsupported_tools', 'oversized', 'unscoped', 'cross_scope'])
def test_preflight_failures_never_dispatch_generation(spend_engine, case):
    if case != 'missing_policy':
        configure(spend_engine)
    raw = sdk()
    if case == 'too_many_tokens':
        raw.models.count_tokens.return_value.total_tokens = 1001
    if case == 'preflight_error':
        raw.models.count_tokens.side_effect = TimeoutError('preflight failed')
    with production_scope(str(ORG_A)):
        wrapped = BudgetedGeminiClient(raw)
    def operation():
        if case == 'unsupported_tools':
            return wrapped.models.generate_content(model=MODEL, contents='test', config={'max_output_tokens': 128, 'tools': ['search']})
        if case == 'oversized':
            return wrapped.models.generate_content(model=MODEL, contents='x' * 100001, config={'max_output_tokens': 128})
        return invoke(wrapped)
    with pytest.raises(BudgetGateError):
        if case == 'unscoped':
            operation()
        else:
            with production_scope(str(ORG_B if case == 'cross_scope' else ORG_A)):
                operation()
    raw.models.generate_content.assert_not_called()
    with Session(spend_engine) as db:
        result = PostgresSpendRepository(db).summary(ORG_A)
        assert not result.get('held_micro_usd', 0)


def test_policy_change_cannot_reset_spend_or_dispatch_old_reservation(spend_engine):
    configure(spend_engine)
    with Session(spend_engine) as db:
        repo = PostgresSpendRepository(db)
        record = repo.reserve(ORG_A, MODEL, 'generate_content', 'policy-race', {})
        reservation_id = record.id
    configure(spend_engine, enabled=False)
    with Session(spend_engine) as db:
        repo = PostgresSpendRepository(db)
        with pytest.raises(BudgetGateError, match='POLICY_CHANGED'):
            repo.transition(ORG_A, reservation_id, 'dispatch')
        db.rollback()
        assert repo.summary(ORG_A)['held_micro_usd'] > 0
        with pytest.raises(BudgetGateError, match='BELOW_COMMITTED'):
            repo.configure(ORG_A, expected_version=2, limit_micro_usd=0, max_inflight=1,
                enabled=False, allowances={MODEL: allowance()}, actor='test-admin')


def test_reported_usage_overrun_disables_policy(spend_engine):
    configure(spend_engine)
    raw = sdk()
    raw.models.generate_content.return_value.usage_metadata = SimpleNamespace(prompt_token_count=2000,
        candidates_token_count=1000, thoughts_token_count=0, total_token_count=3000, tool_use_prompt_token_count=0)
    with production_scope(str(ORG_A)):
        invoke(BudgetedGeminiClient(raw))
    with Session(spend_engine) as db:
        assert PostgresSpendRepository(db).summary(ORG_A)['enabled'] is False


def test_model_alias_change_does_not_settle_with_wrong_price(spend_engine):
    configure(spend_engine)
    raw = sdk()
    raw.models.generate_content.return_value.model_version = 'different-billable-model'
    with production_scope(str(ORG_A)):
        invoke(BudgetedGeminiClient(raw))
    with Session(spend_engine) as db:
        result = PostgresSpendRepository(db).summary(ORG_A)
        assert result['enabled'] is False and result['held_micro_usd'] > 0
        assert result['estimated_spend_micro_usd'] == 0
        assert db.scalar(select(ProviderSpendReservation)).reason == 'MODEL_REPORTED_CHANGED'


def test_count_preflight_and_generation_share_immutable_request_snapshot(spend_engine):
    configure(spend_engine)
    raw = sdk()
    original = ['Authorized input']
    def counted(**kwargs):
        original[0] = 'Unapproved mutation' * 10000
        return SimpleNamespace(total_tokens=10)
    raw.models.count_tokens.side_effect = counted
    with production_scope(str(ORG_A)):
        BudgetedGeminiClient(raw).models.generate_content(model=MODEL, contents=original, config={'max_output_tokens': 128})
    assert raw.models.generate_content.call_args.kwargs['contents'] == ['Authorized input']


@pytest.mark.parametrize('committed', [False, True])
def test_reservation_commit_failure_never_dispatches_or_infers_release(spend_engine, monkeypatch, committed):
    configure(spend_engine)
    raw = sdk()
    original = Session.commit
    def failure(db):
        if committed:
            original(db)
        raise RuntimeError('Test commit acknowledgement lost')
    with production_scope(str(ORG_A)), monkeypatch.context() as patch:
        patch.setattr(Session, 'commit', failure)
        with pytest.raises(RuntimeError, match='acknowledgement lost'):
            invoke(BudgetedGeminiClient(raw))
    raw.models.generate_content.assert_not_called()
    with Session(spend_engine) as db:
        summary = PostgresSpendRepository(db).summary(ORG_A)
        assert (summary['held_micro_usd'] > 0) is committed
        assert db.scalar(select(func.count()).select_from(ProviderSpendReservation)) == int(committed)


def test_embedding_without_reported_usage_retains_budget(spend_engine):
    with Session(spend_engine) as db:
        PostgresSpendRepository(db).configure(ORG_A, expected_version=0, limit_micro_usd=10000,
            max_inflight=1, enabled=True, actor='test-admin', allowances={
                'gemini-embedding-2': allowance(operation='embed_content', output_rate_micro_usd_per_million=0, max_output_tokens=0)})
    raw = sdk()
    raw.models.embed_content.return_value = SimpleNamespace(embeddings=[SimpleNamespace(values=[1.0, 0.0])])
    with production_scope(str(ORG_A)):
        BudgetedGeminiClient(raw).models.embed_content(model='gemini-embedding-2', contents='Offline', config={'output_dimensionality': 2})
    with Session(spend_engine) as db:
        assert PostgresSpendRepository(db).summary(ORG_A)['held_micro_usd'] > 0
        assert db.scalar(select(ProviderSpendReservation)).state == 'RECONCILIATION_REQUIRED'


def test_vision_input_is_copied_and_original_image_remains_usable(spend_engine):
    from PIL import Image
    configure(spend_engine)
    raw = sdk()
    image = Image.new('RGB', (16, 16), (12, 34, 56))
    with production_scope(str(ORG_A)):
        BudgetedGeminiClient(raw).models.generate_content(model=MODEL, contents=[image, 'Offline vision'], config={'max_output_tokens': 128})
    assert raw.models.count_tokens.call_args.kwargs['contents'][0] is not image
    assert image.getpixel((0, 0)) == (12, 34, 56)
    image.close()


def test_expired_allowance_does_not_call_token_preflight_or_generation(spend_engine):
    with Session(spend_engine) as db:
        PostgresSpendRepository(db).configure(ORG_A, expected_version=0, limit_micro_usd=10000,
            max_inflight=1, enabled=True, actor='test-admin', allowances={MODEL: allowance(valid_until=datetime.now(timezone.utc) - timedelta(seconds=1))})
    raw = sdk()
    with production_scope(str(ORG_A)), pytest.raises(BudgetGateError, match='EXPIRED'):
        invoke(BudgetedGeminiClient(raw))
    raw.models.generate_content.assert_not_called()
    raw.models.count_tokens.assert_not_called()


@pytest.mark.parametrize('model', ['gemini-3.1-flash-image', 'veo-3', 'gemini-3.8-flash-tts'])
def test_fixed_price_media_models_cannot_use_text_token_allowance(spend_engine, model):
    with Session(spend_engine) as db:
        with pytest.raises(BudgetGateError, match='METER_UNSUPPORTED'):
            PostgresSpendRepository(db).configure(ORG_A, expected_version=0, limit_micro_usd=10000,
                max_inflight=1, enabled=True, actor='test-admin', allowances={model: allowance()})
        assert PostgresSpendRepository(db).summary(ORG_A)['configured'] is False


def test_pipeline_adapter_exposes_budget_block_without_fake_cloud_success(spend_engine, monkeypatch):
    from google import genai
    from production import provider_routing
    from production.research_service import ResearchAgent
    from production import credential_resolver
    credential_resolver.clear_credential_cache()
    monkeypatch.setattr(credential_resolver, '_resolve_from_db', lambda *args: ['fake-test-only'])
    raw = sdk()
    monkeypatch.setattr(genai, 'Client', lambda **kwargs: raw)
    monkeypatch.setattr(provider_routing, 'active_gemini_key', lambda: 'fake-test-only')
    with production_scope(str(ORG_A)), provider_routing.capture_provider_events() as events:
        result = ResearchAgent().generate_fact_pack('Offline input')
    assert result.external_verification_performed is False
    assert events[0]['outcome'] == 'BLOCKED'
    assert events[-1]['fallback_reason'] == 'BUDGET_POLICY_REQUIRED'
    raw.models.generate_content.assert_not_called()


def test_creative_planner_uses_same_scoped_budget_and_no_model_fallback(spend_engine, monkeypatch):
    import json
    from google import genai
    from app.infrastructure.adapters.gemini_adapter import GeminiCreativePlanningAdapter
    with Session(spend_engine) as db:
        PostgresSpendRepository(db).configure(ORG_A, expected_version=0, limit_micro_usd=100000,
            max_inflight=1, enabled=True, actor='test-admin', allowances={MODEL: allowance(max_output_tokens=8192)})
    raw = sdk()
    raw.models.generate_content.return_value.text = json.dumps({'assistant_message': 'Offline proposal',
        'title': 'Fixture', 'brief': 'Offline', 'script': 'Offline script', 'scenes': []})
    monkeypatch.setattr(genai, 'Client', lambda **kwargs: raw)
    adapter = GeminiCreativePlanningAdapter()
    kwargs = dict(prompt='Offline', history=[], creation_spec={'duration_seconds': 10},
        planner_prompt_template='Test planner', director_prompt_template='Test director', provider_credential_secret='fake-test-only', model_name=MODEL)
    with production_scope(str(ORG_A)):
        message, proposal = adapter.generate_proposal(**kwargs)
        assert message == 'Offline proposal' and proposal['title'] == 'Fixture'
    assert raw.models.generate_content.call_count == 1
    assert raw.models.count_tokens.call_args.kwargs['contents'] == raw.models.generate_content.call_args.kwargs['contents']
    with production_scope(str(ORG_B)), pytest.raises(BudgetGateError, match='POLICY_REQUIRED'):
        adapter.generate_proposal(**kwargs)
    assert raw.models.generate_content.call_count == 1


def test_unknown_pricing_and_missing_pilot_cost_remain_unknown(tmp_path, monkeypatch):
    from production.telemetry import CostTracker
    tracker = CostTracker()
    record = tracker.record_llm_call('script', 'fixture', 'unknown-unpriced-model', 10, 20, 1)
    assert record.cost_usd is None and record.cost_basis == 'UNPRICED'
    telemetry = tracker.build_telemetry(30, tts_chars=100)
    assert telemetry.total_cost_usd is None and telemetry.cost_per_output_minute is None
    import production.pilot_learning as pilot
    from production.contracts import ProductionRun, AutoVideoRequest, RunEnvironment, CostTelemetry
    run = ProductionRun(id='unmetered', request=AutoVideoRequest(request_id='fixture', instruction='Offline'), run_environment=RunEnvironment.PILOT)
    monkeypatch.setattr(pilot, 'run_repository', SimpleNamespace(list_all=lambda **kwargs: [run]))
    report = pilot.PilotLearningService(tmp_path).compile_pilot_report()
    assert report['cost_accounting']['total_cost_usd'] is None
    assert report['cost_accounting']['cost_per_output_minute_usd'] is None
    assert report['cost_accounting']['total_output_minutes'] is None
    run.cost_telemetry = CostTelemetry(total_cost_usd=0.0)
    assert pilot.PilotLearningService(tmp_path).compile_pilot_report()['cost_accounting']['total_cost_usd'] is None


def test_budget_api_admin_revision_and_cross_tenant_reconciliation(spend_engine):
    from app.routers import provider_budgets as api
    from app.routers.auth import require_identity
    from app.infrastructure.database import get_session
    from app.domain.authorization import OrganizationRole
    app = FastAPI()
    app.include_router(api.router, prefix='/api/v1')
    def sessions():
        with Session(spend_engine) as db:
            yield db
    app.dependency_overrides[get_session] = sessions
    client = TestClient(app)
    identity = SimpleNamespace(subject='admin-a', email=None)
    app.dependency_overrides[require_identity] = lambda: identity
    role = SimpleNamespace(find_role=lambda subject, org: OrganizationRole.ADMINISTRATOR if str(org) == str(ORG_A) and subject == 'admin-a'
                           else OrganizationRole.VIEWER if str(org) == str(ORG_A) else None)
    original = api.SqlAlchemyOrganizationMembershipRepository
    api.SqlAlchemyOrganizationMembershipRepository = lambda _: role
    try:
        path = f'/api/v1/organizations/{ORG_A}/provider-budgets/gemini'
        payload = {'expected_version': 0, 'limit_micro_usd': 10000, 'enabled': True, 'max_inflight': 1,
                   'allowances': {MODEL: allowance().model_dump(mode='json')}}
        assert client.put(path, json=payload).status_code == 200
        assert client.put(path, json=payload).status_code == 409
        identity.subject = 'viewer'
        assert client.put(path, json=payload).status_code == 403
        assert client.get(path).json()['actual_billed_micro_usd'] is None
        assert client.get(path.replace(str(ORG_A), str(ORG_B))).status_code == 403
        identity.subject = 'admin-a'
        assert client.put(path, json={**payload, 'expected_version': 1, 'limit_micro_usd': True}).status_code == 422
        response = client.post(path + f'/reservations/{uuid.uuid4()}/reconcile', json={
            'reported_micro_usd': 0, 'confirmed_provider_outcome': True, 'note': 'Offline evidence reviewed'})
        assert response.status_code == 404
    finally:
        api.SqlAlchemyOrganizationMembershipRepository = original
    with Session(spend_engine) as db:
        assert db.scalar(select(func.count()).select_from(ProviderSpendAudit)) == 1


def test_migration_up_and_down_in_private_schema(remote_pg_engine):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    Organization.metadata.create_all(remote_pg_engine, tables=[Organization.__table__])
    location = Path(__file__).resolve().parents[1] / 'services/control-plane/alembic/versions/0025_provider_spend_guards.py'
    spec = importlib.util.spec_from_file_location('budget_migration', location)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    schema = remote_pg_engine.get_execution_options()['schema_translate_map'][None]
    with remote_pg_engine.begin() as connection:
        # schema_translate_map applies to SQLAlchemy DDL, not the migration's
        # raw PostgreSQL lock/check statements. Bind both to this UUID schema.
        connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            assert inspect(connection).has_table('provider_spend_policies', schema=schema)
            migration.downgrade()
            assert not inspect(connection).has_table('provider_spend_policies', schema=schema)
