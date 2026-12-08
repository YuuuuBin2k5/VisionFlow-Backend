"""Real SQL lookups of thumbnail targets; provider calls remain offline."""
import sys
from pathlib import Path
import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from app.infrastructure.models import PublicationAttempt, PublisherConnection, VideoProject, WorkflowRun, WorkflowStep
from app.routers import workflows


@compiles(JSONB, 'sqlite')
def sqlite_jsonb(_type, _compiler, **_kwargs):
    return 'JSON'


@pytest.fixture
def database():
    engine = create_engine('sqlite://')
    # This tests tenant/query behavior, not PostgreSQL-specific index semantics.
    for model in (VideoProject, WorkflowRun, PublisherConnection, PublicationAttempt, WorkflowStep):
        model.__table__.create(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql('DROP INDEX uq_publication_attempts_one_active')
    with Session(engine) as session:
        yield session
    engine.dispose()


def setup_workflow(session, org, *, connection_org=None, provider='youtube', connection_status='active'):
    project = VideoProject(id=uuid.uuid4(), organization_id=org, title='test', brief='test')
    workflow = WorkflowRun(id=uuid.uuid4(), project_id=project.id, state='PUBLISHED', idempotency_key=str(uuid.uuid4()))
    connection = PublisherConnection(id=uuid.uuid4(), organization_id=connection_org or org, provider=provider,
        provider_account_id='channel-test', display_name='test', encrypted_refresh_token='encrypted-test-only',
        connected_by_subject='test', status=connection_status)
    attempt = PublicationAttempt(id=uuid.uuid4(), workflow_run_id=workflow.id, publisher_connection_id=connection.id,
        attempt_number=1, state='succeeded', requested_by_subject='test', external_video_id='video-original')
    session.add_all([project, workflow, connection, attempt])
    session.commit()
    return workflow, connection, attempt


def test_anonymous_thumbnail_update_is_rejected_before_provider_access():
    app = FastAPI()
    app.include_router(workflows.router)
    response = TestClient(app).post(f'/workflows/{uuid.uuid4()}/publication/youtube-set-thumbnail',
        json={'organization_id': str(uuid.uuid4())})
    assert response.status_code == 401


def test_other_tenant_workflow_cannot_resolve_video(database):
    owner, attacker = uuid.uuid4(), uuid.uuid4()
    workflow, _, _ = setup_workflow(database, owner)
    with pytest.raises(HTTPException) as error:
        workflows._resolve_youtube_thumbnail_target(database, attacker, workflow.id)
    assert error.value.status_code == 404


@pytest.mark.parametrize('mismatch', ['tenant', 'provider', 'disabled', 'missing_token'])
def test_never_substitutes_another_connection(database, mismatch):
    owner = uuid.uuid4()
    workflow, connection, _ = setup_workflow(database, owner,
        connection_org=uuid.uuid4() if mismatch == 'tenant' else owner,
        provider='tiktok' if mismatch == 'provider' else 'youtube',
        connection_status='disabled' if mismatch == 'disabled' else 'active')
    if mismatch == 'missing_token':
        connection.encrypted_refresh_token = ''
    # Even with another eligible connection, the original must be used.
    database.add(PublisherConnection(id=uuid.uuid4(), organization_id=owner, provider='youtube',
        provider_account_id='another-channel', display_name='other', encrypted_refresh_token='other-test-only',
        connected_by_subject='test', status='active'))
    database.commit()
    with pytest.raises(HTTPException) as error:
        workflows._resolve_youtube_thumbnail_target(database, owner, workflow.id)
    assert error.value.status_code == 400


def test_latest_attempt_keeps_its_original_channel(database):
    owner = uuid.uuid4()
    workflow, connection, _ = setup_workflow(database, owner)
    database.add(PublicationAttempt(id=uuid.uuid4(), workflow_run_id=workflow.id,
        publisher_connection_id=connection.id, attempt_number=2, state='succeeded',
        requested_by_subject='test', external_video_id='latest-video'))
    database.commit()
    video_id, actual_connection = workflows._resolve_youtube_thumbnail_target(database, owner, workflow.id)
    assert video_id == 'latest-video'
    assert actual_connection.id == connection.id


def test_invalid_legacy_connection_reference_is_a_client_error(database):
    owner = uuid.uuid4()
    workflow, _, attempt = setup_workflow(database, owner)
    attempt.external_video_id = None
    database.add(WorkflowStep(id=uuid.uuid4(), workflow_run_id=workflow.id, step_key='publish', state='completed',
        output_payload={'external_video_id': 'video', 'publisher_connection_id': 'not-a-uuid'}))
    database.commit()
    with pytest.raises(HTTPException) as error:
        workflows._resolve_youtube_thumbnail_target(database, owner, workflow.id)
    assert error.value.status_code == 400


def test_denied_membership_stops_before_any_target_lookup(database, monkeypatch):
    authorizer = Mock()
    authorizer.require.side_effect = PermissionError('denied')
    monkeypatch.setattr(workflows, 'AuthorizeOrganization', lambda *args: authorizer)
    resolve = Mock()
    monkeypatch.setattr(workflows, '_resolve_youtube_thumbnail_target', resolve)
    with pytest.raises(HTTPException) as error:
        workflows.set_youtube_thumbnail_endpoint(uuid.uuid4(),
            workflows.SetYouTubeThumbnailRequest(organization_id=uuid.uuid4()),
            identity=SimpleNamespace(subject='test'), session=database)
    assert error.value.status_code == 403
    resolve.assert_not_called()


def test_cross_tenant_endpoint_does_not_initialize_provider(database, monkeypatch):
    import requests
    owner = uuid.uuid4()
    workflow, _, _ = setup_workflow(database, owner)
    monkeypatch.setattr(workflows, 'AuthorizeOrganization', lambda *args: Mock())
    http = Mock()
    monkeypatch.setattr(requests, 'Session', http)
    with pytest.raises(HTTPException) as error:
        workflows.set_youtube_thumbnail_endpoint(workflow.id,
            workflows.SetYouTubeThumbnailRequest(organization_id=uuid.uuid4()),
            identity=SimpleNamespace(subject='test'), session=database)
    assert error.value.status_code == 404
    http.assert_not_called()
