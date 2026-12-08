"""Opt-in full built app -> real localhost Production API, offline providers."""
import json
import base64
import time
import os
from pathlib import Path
import shutil
import subprocess
import uuid

import pytest
from fastapi.responses import FileResponse, JSONResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from test_production_tenant_boundary import boundary, ORG_A
from test_remote_render_integration import serve
from test_remote_render_repository import remote_pg_engine


def test_full_app_script_render_recovery(offline_production_runtime, tmp_path, monkeypatch, request):
    if os.getenv('VISIONFLOW_RUN_WEB_PILOT') != '1':
        pytest.skip('Opt in full-app browser pilot; never live providers')
    executor, voice, renderer, resolver = offline_production_runtime
    # Distinct generated, owned fixtures make a real scene change observable.
    import imageio_ffmpeg
    alternate = tmp_path / 'second-scene.mp4'
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), '-y', '-f', 'lavfi', '-i',
        'testsrc2=s=160x90:d=3', '-vf', 'hue=h=90', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(alternate)],
        check=True, capture_output=True, timeout=30)
    resolve = resolver.side_effect
    async def two_scenes(*args, **kwargs):
        resolved = await resolve(*args, **kwargs)
        for item in resolved.resolutions:
            if item.scene_id == 'scene_2':
                item.selected_candidate.media_url = str(alternate)
                item.selected_candidate.asset_id = 'generated-orange-scene'
        return resolved
    resolver.side_effect = two_scenes
    api_root = tmp_path / 'api'
    api_root.mkdir()
    app, client, login = boundary.__wrapped__(api_root, monkeypatch)
    login()
    financial_engine = None
    if os.getenv('VISIONFLOW_RUN_GEMINI_PREPARATION_BROWSER') == '1':
        from sqlalchemy.orm import Session
        from app.infrastructure.models import Organization, ProviderSpendPolicy, ProviderSpendReservation, ProviderSpendAudit
        from app.infrastructure.spend_repository import PostgresSpendRepository
        from app.infrastructure.database import get_session
        from app.routers import provider_budgets
        from app.domain.authorization import OrganizationRole
        from types import SimpleNamespace
        from test_provider_spend import allowance, MODEL
        financial_engine = request.getfixturevalue('remote_pg_engine')
        Organization.metadata.create_all(financial_engine, tables=[Organization.__table__, ProviderSpendPolicy.__table__, ProviderSpendReservation.__table__, ProviderSpendAudit.__table__])
        with Session(financial_engine) as db:
            db.add(Organization(id=uuid.UUID(ORG_A), slug='web-gemini-fixture', name='Offline Gemini fixture'))
            db.commit()
            PostgresSpendRepository(db).configure(ORG_A, expected_version=0, limit_micro_usd=20000,
                max_inflight=1, enabled=False, actor='fixture-admin', allowances={MODEL: allowance(max_output_tokens=8192)})
        def sessions():
            with Session(financial_engine) as db: yield db
        app.dependency_overrides[get_session] = sessions
        monkeypatch.setattr(provider_budgets, 'SqlAlchemyOrganizationMembershipRepository', lambda db: SimpleNamespace(
            find_role=lambda subject, org: OrganizationRole.ADMINISTRATOR if subject == 'editor-a' and str(org) == ORG_A else None))
        app.include_router(provider_budgets.router, prefix='/api/v1')
    frontend = Path(__file__).resolve().parents[2] / 'VisionFlow_Client'
    output = Path(__file__).resolve().parents[2] / '.tools' / ('web-pilot-' + uuid.uuid4().hex)
    output.mkdir()
    actual = renderer.render._mock_wraps
    attempts = []
    def recoverable(*args, **kwargs):
        attempts.append(kwargs.get('run_id'))
        if len(attempts) == 1:
            raise RuntimeError('PILOT_RENDER_FAILURE: offline renderer unavailable once')
        return actual(*args, **kwargs)
    renderer.render.side_effect = recoverable
    app.mount('/assets', StaticFiles(directory=frontend / 'dist/assets', check_dir=False), name='app-assets')
    @app.get('/pilot-login')
    def fixture_login():
        claims = base64.urlsafe_b64encode(json.dumps({'org_id': ORG_A, 'sub': 'editor-a',
            'exp': int(time.time()) + 3600}).encode()).decode().rstrip('=')
        token = 'test.' + claims + '.local-test-only'
        return HTMLResponse('<meta charset="utf-8"><h1>VisionFlow offline test</h1><p>Fixture identity/providers; không phải tài khoản thật.</p>'
            '<button onclick=\'localStorage.setItem("agentbot.access_token",' + json.dumps(token) +
            ');location.assign("/auto_production")\'>Mở app thử nghiệm</button>')
    assert client.get('/pilot-login').status_code == 200
    hold = int(os.getenv('VISIONFLOW_WEB_PILOT_HOLD_SECONDS', '0'))
    assert 0 <= hold <= 3600, 'Manual hold must be 0..3600 seconds'
    @app.get('/{path:path}')
    def static_app(path: str):
        if path.startswith('api/'):
            return JSONResponse({'detail': 'Offline fixture does not supply this capability'}, status_code=404)
        return FileResponse(frontend / 'dist/index.html')
    with serve(app) as base:
        env = {**os.environ, 'VITE_VISIONFLOW_API_URL': base + '/api/v1'}
        build = subprocess.run(['npm.cmd' if os.name == 'nt' else 'npm', 'run', 'build'], cwd=frontend,
            env=env, capture_output=True, text=True, timeout=120)
        assert build.returncode == 0, build.stdout + build.stderr
        result = subprocess.run(['node', str(frontend / 'tests/web-pilot-browser.mjs'), base + '/auto_production',
            str(output), ORG_A], cwd=frontend, capture_output=True, text=True, timeout=180)
        print('WEB_PILOT_EVIDENCE=' + str(output))
        assert result.returncode == 0, result.stdout + result.stderr
        from production.tenant_scope import production_scope
        from production.repositories.run_repository import run_repository
        with production_scope(ORG_A, 'editor-a'):
            runs = run_repository.list_all()
        assert len(runs) == 1, 'Repeated UI action created duplicate runs'
        if financial_engine is not None:
            from google import genai
            genai.Client.assert_not_called()
            with Session(financial_engine) as db:
                cost_state = PostgresSpendRepository(db).summary(ORG_A)
                assert not cost_state['enabled'] and cost_state['held_micro_usd'] == cost_state['estimated_spend_micro_usd'] == 0
        run = runs[0]
        assert run.status.value == 'NEEDS_REVIEW' and run.human_review is None
        assert len(run.editor_plan.scenes) >= 2 and run.render_artifact.duration_seconds >= 8
        shutil.copyfile(run.render_artifact.internal_file_path, output / 'video.mp4')
        (output / 'receipt.json').write_text(json.dumps({'run': run.model_dump(mode='json'), 'render_attempts': attempts,
            'scope': 'Full built app, fixture identity/providers, actual HTTP/render/browser; not OIDC/live quality.'},
            ensure_ascii=False, indent=2), encoding='utf-8')

        if hold:
            print('MANUAL_WEB_PILOT=' + base + '/pilot-login', flush=True)
            print('Fixture only. Server closes after ' + str(hold) + ' seconds or Ctrl+C.', flush=True)
            time.sleep(hold)
