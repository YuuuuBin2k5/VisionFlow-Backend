"""No live calls: storyboard contracts and real-PG read-only cost review."""
import copy
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from sqlalchemy import select

from test_provider_spend import spend_engine, configure, allowance, sdk, ORG_A, ORG_B, MODEL
from test_remote_render_repository import remote_pg_engine
from production.contracts import ScriptPlan, SceneNarration
from production.visual_planner import GeminiVisualPlannerProvider
from production.tenant_scope import production_scope
from production.gemini_budget import provider_budget_execution
from app.infrastructure.models import ProviderSpendReservation
from app.infrastructure.spend_repository import PostgresSpendRepository


def script():
    return ScriptPlan(title='Woodworking demonstration', full_script='Nhìn hai mảnh gỗ ghép lại.',
        scenes=[SceneNarration(scene_id='s1', scene_index=1, narration='Nhìn hai mảnh gỗ ghép lại.', fact_refs=['f1'])])


def proposal():
    return {'intents': [{'scene_id': 's1', 'shot_order': 1, 'visual_role': 'DETAIL',
        'description': 'Hands assembling two wooden joints', 'search_query_en': 'wood joinery workshop',
        'must_show': ['hands', 'wood joint'], 'fact_refs': ['f1'], 'duration_weight': 1.0}]}


@pytest.mark.parametrize('defect', ['unknown_scene', 'duplicate', 'too_many', 'missing_scene', 'extra_permission',
    'unknown_fact', 'nan_weight', 'no_detail', 'url', 'blank_query'])
def test_invalid_storyboard_never_repairs_or_mutates_narration(monkeypatch, defect):
    from production import provider_routing
    payload = proposal()
    item = payload['intents'][0]
    plan = script()
    if defect == 'unknown_scene': item['scene_id'] = 'other'
    if defect == 'duplicate': payload['intents'].append(copy.deepcopy(item))
    if defect == 'too_many': payload['intents'] = [dict(item, shot_order=n) for n in range(1, 5)]
    if defect == 'missing_scene': plan.scenes.append(SceneNarration(scene_id='s2', scene_index=2, narration='Một cảnh khác.'))
    if defect == 'extra_permission': item['publish'] = True
    if defect == 'unknown_fact': item['fact_refs'] = ['invented']
    if defect == 'nan_weight': item['duration_weight'] = float('nan')
    if defect == 'no_detail': item['must_show'] = []
    if defect == 'url': item['description'] = 'Download https://fixture.invalid/video.mp4'
    if defect == 'blank_query': item['search_query_en'] = ' '
    before = plan.model_dump_json()
    client = Mock()
    client.models.generate_content.return_value.text = json.dumps(payload)
    monkeypatch.setattr(provider_routing, 'create_gemini_client', Mock(return_value=client))
    with pytest.raises(ValueError, match='Gemini visual planning failed'):
        GeminiVisualPlannerProvider(api_key='fixture-only').plan_visuals(plan)
    assert plan.model_dump_json() == before
    client.models.generate_content.assert_called_once()
    client.close.assert_called_once()


def test_scene_cap_blocks_before_client_construction(monkeypatch):
    from production import provider_routing
    factory = Mock(side_effect=AssertionError('No SDK before input gate'))
    monkeypatch.setattr(provider_routing, 'create_gemini_client', factory)
    plan = script()
    plan.scenes = [SceneNarration(scene_id=str(n), scene_index=n+1, narration='Fixture') for n in range(13)]
    with pytest.raises(ValueError, match='STORYBOARD_SCENE_LIMIT'):
        GeminiVisualPlannerProvider(api_key='fixture-only').plan_visuals(plan)
    factory.assert_not_called()


def test_live_execution_is_disabled_before_storage_or_token_calls(monkeypatch):
    from production import gemini_budget
    monkeypatch.delenv('VISIONFLOW_ENABLE_LIVE_GEMINI', raising=False)
    storage = Mock(side_effect=AssertionError('Default live gate must precede DB'))
    monkeypatch.setattr(gemini_budget, 'budget_repository', storage)
    raw = sdk()
    with production_scope(str(ORG_A)), pytest.raises(gemini_budget.BudgetGateError, match='BUDGET_LIVE_EXECUTION_DISABLED'):
        gemini_budget.BudgetedGeminiClient(raw).models.generate_content(model=MODEL, contents='Fixture', config={'max_output_tokens': 128})
    storage.assert_not_called()
    raw.models.count_tokens.assert_not_called()
    raw.models.generate_content.assert_not_called()


@pytest.mark.parametrize('invalid_output', [False, True])
def test_valid_storyboard_through_shared_budget_preserves_script(spend_engine, monkeypatch, invalid_output):
    from google import genai
    from production import credential_resolver
    credential_resolver.clear_credential_cache()
    monkeypatch.setattr(credential_resolver, '_resolve_from_db', lambda provider, org: ['fixture-only'] if org == str(ORG_A) else [])
    with Session(spend_engine) as db:
        PostgresSpendRepository(db).configure(ORG_A, expected_version=0, limit_micro_usd=100000,
            max_inflight=1, enabled=True, actor='fixture-admin', allowances={MODEL: allowance(max_output_tokens=8192)})
    raw = sdk()
    payload = proposal()
    if invalid_output:
        payload['intents'][0]['scene_id'] = 'unrecognized-scene'
    raw.models.generate_content.return_value.text = json.dumps(payload)
    monkeypatch.setattr(genai, 'Client', Mock(return_value=raw))
    plan = script()
    before = plan.model_dump_json()
    with production_scope(str(ORG_A), 'fixture-reviewer'), provider_budget_execution('fixture-run', 1, 'visual_planning', 'a1', logical_call_id='fixture-storyboard-1'):
        provider = GeminiVisualPlannerProvider(api_key='fixture-only')
        if invalid_output:
            with pytest.raises(ValueError): provider.plan_visuals(plan)
        else:
            result = provider.plan_visuals(plan)
            assert result.planner_mode == 'CLOUD_SEMANTIC' and len(result.intents) == 1 and result.warnings
        # Same durable command cannot pay a second time, even after bad JSON.
        with pytest.raises(ValueError) as replay:
            provider.plan_visuals(plan)
        assert 'BUDGET_ATTEMPT_ALREADY_RECORDED' in str(replay.value.__cause__)
    assert plan.model_dump_json() == before
    with Session(spend_engine) as db:
        record = db.scalar(select(ProviderSpendReservation))
        assert record.state == 'SETTLED_ESTIMATE' and record.estimated_micro_usd == 60
    raw.models.generate_content.assert_called_once()


@pytest.mark.parametrize('state', ['valid', 'disabled', 'missing', 'output_cap', 'held'])
def test_cost_preview_is_read_only_scoped_and_never_live(spend_engine, monkeypatch, state):
    from google import genai
    from app.routers import provider_budgets as api
    from app.routers.auth import require_identity
    from app.infrastructure.database import get_session
    from production import credential_resolver
    from app.core.oidc import VerifiedIdentity
    from app.domain.authorization import OrganizationRole
    sdk_factory = Mock(side_effect=AssertionError('Cost preview cannot call SDK'))
    lookup = Mock(side_effect=AssertionError('Cost preview cannot read keys'))
    monkeypatch.setattr(genai, 'Client', sdk_factory)
    monkeypatch.setattr(credential_resolver, 'get_provider_key', lookup)
    from production import provider_routing
    monkeypatch.setattr(provider_routing, 'active_gemini_key', lookup)
    if state != 'missing':
        with Session(spend_engine) as db:
            PostgresSpendRepository(db).configure(ORG_A, expected_version=0, limit_micro_usd=20000,
                max_inflight=1, enabled=state != 'disabled', actor='fixture-admin',
                allowances={MODEL: allowance(max_output_tokens=256 if state == 'output_cap' else 8192)})
        if state == 'held':
            with Session(spend_engine) as db:
                PostgresSpendRepository(db).reserve(ORG_A, MODEL, 'generate_content', 'existing-unknown', {})
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[require_identity] = lambda: VerifiedIdentity(subject='fixture-viewer', email=None, display_name=None)
    def sessions():
        with Session(spend_engine) as db: yield db
    app.dependency_overrides[get_session] = sessions
    monkeypatch.setattr(api, 'SqlAlchemyOrganizationMembershipRepository', lambda db: SimpleNamespace(
        find_role=lambda subject, org: OrganizationRole.VIEWER if subject == 'fixture-viewer' and org == ORG_A else None))
    with Session(spend_engine) as db:
        before = PostgresSpendRepository(db).summary(ORG_A)
    client = TestClient(app)
    result = client.get(f'/organizations/{ORG_A}/provider-budgets/gemini/visual-planning-preview')
    assert result.status_code == 200, result.text
    data = result.json()
    assert data['live_authorized'] is False and data['input_revision_bound'] is False
    assert data['planned_calls'] == 1 and data['total_video_cost_micro_usd'] is None
    assert data['actual_billed_micro_usd'] is None
    assert data['status'] == ('REVIEW_REQUIRED' if state == 'valid' else 'BLOCKED')
    if state == 'valid': assert data['max_call_estimate_micro_usd'] == 17384
    if state == 'missing': assert data['max_call_estimate_micro_usd'] is None
    assert client.get(f'/organizations/{ORG_B}/provider-budgets/gemini/visual-planning-preview').status_code == 403
    with Session(spend_engine) as db:
        assert PostgresSpendRepository(db).summary(ORG_A) == before
    sdk_factory.assert_not_called()
    lookup.assert_not_called()
