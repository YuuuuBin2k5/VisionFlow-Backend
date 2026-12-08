"""The HTTP approval command must carry the version displayed to the reviewer."""
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from production import production_controller as controller


@pytest.mark.parametrize('payload', [
    {'reviewer': 'editor', 'decision': 'APPROVED'},
    {'reviewer': 'editor', 'decision': 'APPROVED', 'expected_revision': 0},
    {'reviewer': 'editor', 'decision': 'APPROVED', 'expected_artifact_sha256': 'a' * 64},
])
def test_approval_rejects_absent_version_snapshot(monkeypatch, payload):
    submit = Mock()
    monkeypatch.setattr(controller.human_review_service, 'submit_review', submit)
    with pytest.raises(HTTPException) as error:
        controller._handle_submit_review('run', controller.ReviewSubmissionPayload(**payload))
    assert error.value.status_code == 400
    submit.assert_not_called()


def test_review_snapshot_reaches_application_service(monkeypatch):
    submit = Mock(return_value='record')
    monkeypatch.setattr(controller.human_review_service, 'submit_review', submit)
    payload = controller.ReviewSubmissionPayload(reviewer='editor', decision='APPROVED',
        expected_revision=4, expected_artifact_sha256='a' * 64, notes='Reviewed manually')
    assert controller._handle_submit_review('run', payload) == 'record'
    assert submit.call_args.kwargs['expected_revision'] == 4
    assert submit.call_args.kwargs['expected_artifact_sha256'] == 'a' * 64


def test_render_workers_register_maps_db_unavailable_to_503(monkeypatch):
    from sqlalchemy.exc import OperationalError
    from app.routers import render_workers
    from production.remote_worker_auth import WorkerIdentity

    session = Mock()
    monkeypatch.setattr(
        render_workers.PostgresRenderWorkerRepository,
        'register_worker',
        Mock(side_effect=OperationalError('SELECT 1', {}, Exception('connection refused'))),
    )
    payload = render_workers.Registration(
        platform='Windows',
        renderer_version='canonical-v1',
        ffmpeg_version='ffmpeg version 7.1',
        capabilities=['canonical-v1', 'ffmpeg', 'h264', 'aac'],
        max_concurrent_jobs=1,
    )
    identity = WorkerIdentity(worker_id='desktop-main', capabilities=('canonical-v1', 'ffmpeg', 'h264', 'aac'))
    with pytest.raises(HTTPException) as exc:
        render_workers.register(payload, identity=identity, session=session, repo=Mock())
    assert exc.value.status_code == 503
    assert 'Durable render queue unavailable' in str(exc.value.detail)
    session.rollback.assert_called_once()
