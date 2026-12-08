"""HTTP credential lifecycle and cache effects; SQLite, fake keys, no providers."""
import base64
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from app.core.credential_cipher import ProviderCredentialCipher
from app.core.oidc import VerifiedIdentity
from app.domain.authorization import OrganizationRole
from app.infrastructure.database import get_session
from app.infrastructure.models import ProviderCredential, ProviderCredentialAuditEvent
from app.routers import credentials as router
from app.routers.auth import require_identity
from production import credential_resolver as resolver


@compiles(JSONB, 'sqlite')
def sqlite_jsonb(_type, _compiler, **_kwargs):
    return 'JSON'


@pytest.fixture
def runtime(monkeypatch):
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    ProviderCredential.__table__.create(engine)
    ProviderCredentialAuditEvent.__table__.create(engine)
    org = uuid.uuid4()
    monkeypatch.setenv('VISIONFLOW_CREDENTIAL_ENCRYPTION_KEY', base64.urlsafe_b64encode(b'T' * 32).decode())
    cipher = ProviderCredentialCipher.from_env()
    resolver.clear_credential_cache()
    with Session(engine) as session:
        def lookup(provider, organization):
            if organization is None:
                return []
            aliases = ['gemini', 'google'] if provider in ('gemini', 'google') else [provider]
            rows = session.scalars(select(ProviderCredential).where(ProviderCredential.organization_id == uuid.UUID(organization),
                ProviderCredential.provider.in_(aliases), ProviderCredential.status == 'active').order_by(ProviderCredential.priority)).all()
            return [cipher.decrypt(row.secret_ciphertext) for row in rows]
        monkeypatch.setattr(resolver, '_resolve_from_db', lookup)
        membership = SimpleNamespace(find_role=lambda subject, selected: OrganizationRole.ADMINISTRATOR
            if subject == 'test-editor' and selected == org else None)
        monkeypatch.setattr(router, 'SqlAlchemyOrganizationMembershipRepository', lambda _: membership)
        app = FastAPI()
        app.include_router(router.router)
        app.dependency_overrides[get_session] = lambda: session
        app.dependency_overrides[require_identity] = lambda: VerifiedIdentity(subject='test-editor', email=None, display_name=None)
        yield org, TestClient(app), session
    resolver.clear_credential_cache()
    engine.dispose()


def test_create_reorder_disable_reenable_delete_invalidate_committed_cache(runtime):
    org, client, _ = runtime
    path = f'/organizations/{org}/provider-credentials'
    assert resolver.get_provider_keys('gemini', str(org)) == []
    first = client.post(path, json={'provider': 'gemini', 'label': 'first', 'secret': 'first-offline-key'})
    assert first.status_code == 201, first.text
    assert 'first-offline-key' not in first.text
    first_id = first.json()['id']
    assert resolver.get_provider_keys('gemini', str(org)) == ['first-offline-key']
    assert resolver.get_provider_keys('google', str(org)) == ['first-offline-key']
    second = client.post(path, json={'provider': 'gemini', 'label': 'second', 'secret': 'second-offline-key'})
    assert second.status_code == 201, second.text
    second_id = second.json()['id']
    assert client.post(path + '/reorder', json={'provider': 'gemini', 'credential_ids': [second_id, first_id]}).status_code == 200
    assert resolver.get_provider_keys('gemini', str(org)) == ['second-offline-key', 'first-offline-key']
    assert client.patch(path + '/' + second_id, json={'status': 'disabled'}).status_code == 200
    assert resolver.get_provider_keys('google', str(org)) == ['first-offline-key']
    assert client.patch(path + '/' + second_id, json={'status': 'active'}).status_code == 200
    assert resolver.get_provider_keys('gemini', str(org)) == ['second-offline-key', 'first-offline-key']
    assert client.delete(path + '/' + second_id).status_code == 204
    assert resolver.get_provider_keys('gemini', str(org)) == ['first-offline-key']


def test_foreign_id_and_wrong_membership_cannot_mutate_credentials_or_cache(runtime):
    org, client, session = runtime
    foreign = uuid.uuid4()
    record = ProviderCredential(organization_id=foreign, provider='gemini', label='foreign',
        secret_ciphertext=ProviderCredentialCipher.from_env().encrypt('foreign-offline-key'),
        secret_fingerprint='test-fingerprint', priority=1, status='active', capabilities={}, created_by_subject='test-other')
    session.add(record)
    session.commit()
    assert resolver.get_provider_keys('gemini', str(foreign)) == ['foreign-offline-key']
    assert client.patch(f'/organizations/{org}/provider-credentials/{record.id}', json={'status': 'disabled'}).status_code == 404
    assert client.patch(f'/organizations/{foreign}/provider-credentials/{record.id}', json={'status': 'disabled'}).status_code == 403
    assert resolver.get_provider_keys('gemini', str(foreign)) == ['foreign-offline-key']
    assert session.get(ProviderCredential, record.id).status == 'active'
