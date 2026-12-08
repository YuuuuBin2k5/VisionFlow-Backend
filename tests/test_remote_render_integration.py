"""Real PostgreSQL + TCP HTTP + remote worker + FFmpeg + final QC.

Only the cloud object store is substituted, with scoped HTTP PUT/GET grants.
All persistent test state is confined to pytest temp dirs and a random PG schema.
"""
from __future__ import annotations

import base64
import json
import importlib
import os
import socket
import subprocess
import threading
import time
import uuid
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests
import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from sqlalchemy.orm import Session

from test_remote_render_repository import remote_pg_engine
from app.infrastructure.database import get_session
from app.infrastructure.models import RenderJob
from app.routers import render_workers
from app.routers.auth import require_identity
from production.artifact_storage import ArtifactStorage, get_artifact_storage
from production.canonical_renderer import CanonicalFFmpegRenderer
from production.contracts import AutoVideoRequest, EditorPlan, ProductionRun, ScenePlan, ShotPlan, AudioTrackPlan, AudioClipPlan
from production.remote_manifest import PortableRenderManifest, sha256_file
from production.remote_render import enqueue_remote_render, load_remote_run
from production.remote_worker_auth import worker_scope_middleware
from production.render_handoff import render_handoff
from worker.remote_render_worker import RemoteRenderWorker, WorkerConfig, WorkerHttpClient

TOKEN_A = "test-only-desktop-a-" + "a" * 32
TOKEN_B = "test-only-desktop-b-" + "b" * 32


class HttpObjectStorage:
    def __init__(self):
        self.objects = {}
        self.grants = {}
        self.base = ""
        self.gets = 0
        self.puts = 0

    def put_file(self, ref, path, mime):
        self.objects[ref] = (path.read_bytes(), {"sha256": sha256_file(path)})

    def object_exists(self, ref):
        return ref in self.objects

    def metadata(self, ref):
        data, metadata = self.objects[ref]
        return {"ContentLength": len(data), "Metadata": metadata, 'ContentType': 'image/png' if ref.endswith('.png') else 'video/mp4'}

    def download_to(self, ref, path):
        path.write_bytes(self.objects[ref][0])

    def grant(self, method, ref, checksum=""):
        token = uuid.uuid4().hex
        self.grants[token] = (method, ref, checksum)
        return self.base + "/test-objects/" + token

    def presigned_download(self, ref):
        return self.grant("GET", ref)

    def presigned_upload(self, ref, checksum):
        return {"storage_ref": ref, "upload_url": self.grant("PUT", ref, checksum),
                "headers": {"Content-Type": "video/mp4", "x-amz-meta-sha256": checksum}}

    def mount(self, app):
        @app.api_route("/test-objects/{token}", methods=["GET", "PUT"])
        async def object_transport(token: str, request: Request):
            # Object transport must not receive API credentials.
            assert "authorization" not in request.headers
            assert "x-visionflow-worker-id" not in request.headers
            grant = self.grants.get(token)
            if grant is None or grant[0] != request.method:
                raise HTTPException(403)
            method, ref, checksum = grant
            if method == "GET":
                self.gets += 1
                data = self.objects[ref][0]
                mime = 'image/png' if ref.endswith('.png') else 'video/mp4'
                if request.headers.get('range', '').startswith('bytes='):
                    start, _, end = request.headers['range'][6:].partition('-')
                    start, end = int(start or 0), min(int(end) if end else len(data)-1, len(data)-1)
                    return Response(data[start:end+1], status_code=206, media_type=mime,
                        headers={'Content-Range': f'bytes {start}-{end}/{len(data)}', 'Accept-Ranges': 'bytes'})
                return Response(data, media_type=mime, headers={'Accept-Ranges': 'bytes'})
            assert request.headers.get("x-amz-meta-sha256") == checksum
            self.puts += 1
            self.objects[ref] = (await request.body(), {"sha256": checksum})
            return Response(status_code=200)


@contextmanager
def serve(app):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(.02)
    assert server.started, "Test HTTP server did not start"
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=15)
        sock.close()


@pytest.fixture
def http_runtime(remote_pg_engine, tmp_path, monkeypatch):
    with _http_runtime(remote_pg_engine, tmp_path, monkeypatch, HttpObjectStorage()) as runtime:
        yield runtime


@contextmanager
def _http_runtime(remote_pg_engine, tmp_path, monkeypatch, storage):
    runs = importlib.import_module("production.repositories.run_repository")
    import app.infrastructure.database as database
    monkeypatch.setattr(runs, "STORAGE_DIR", tmp_path / "runs")
    runs.STORAGE_DIR.mkdir()
    monkeypatch.setattr(runs.run_repository, "_runs", {})
    monkeypatch.setattr(database, "get_engine", lambda: remote_pg_engine)
    monkeypatch.setenv("VISIONFLOW_RENDER_POLICY", "LOCAL_ONLY")
    monkeypatch.setenv("VISIONFLOW_RENDER_JOB_BACKEND", "postgres")
    monkeypatch.setenv("VISIONFLOW_WORKER_TOKENS", json.dumps({"desktop-a": TOKEN_A, "desktop-b": TOKEN_B}))
    app = FastAPI()
    app.include_router(render_workers.router, prefix="/api/v1")
    app.middleware("http")(worker_scope_middleware)
    if isinstance(storage, HttpObjectStorage):
        storage.mount(app)
    def sessions():
        with Session(remote_pg_engine) as session:
            yield session
    app.dependency_overrides[get_session] = sessions
    app.dependency_overrides[get_artifact_storage] = lambda: storage
    app.dependency_overrides[require_identity] = lambda: SimpleNamespace(subject="operator-test")
    @app.post("/api/v1/production/review")
    def protected_general_route():
        return {"not_called_with_worker_token": True}
    from production.production_controller import _handle_get_run, _handle_get_video, _handle_playback, _handle_technical_recheck
    app.add_api_route("/api/v1/production/runs/{run_id}", _handle_get_run, methods=["GET"])
    app.add_api_route("/api/v1/production/runs/{run_id}/video", _handle_get_video, methods=["GET"])
    app.add_api_route("/api/v1/production/runs/{run_id}/playback", _handle_playback, methods=["GET"])
    app.add_api_route("/api/v1/production/runs/{run_id}/technical-recheck", _handle_technical_recheck, methods=["POST"])
    import production.artifact_storage as artifacts
    monkeypatch.setattr(artifacts, "get_artifact_storage", lambda: storage)
    monkeypatch.setattr('production.remote_render.get_artifact_storage', lambda: storage)
    with serve(app) as base:
        if isinstance(storage, HttpObjectStorage):
            storage.base = base
        yield SimpleNamespace(base=base, app=app, storage=storage, engine=remote_pg_engine, tmp=tmp_path)


@pytest.fixture
def s3_runtime(remote_pg_engine, tmp_path, monkeypatch):
    import boto3
    from botocore.config import Config
    from worker.services.visionflow_object_storage import S3CompatibleObjectStorage, VisionFlowObjectStorageSettings

    origin = os.getenv("VISIONFLOW_TEST_S3_ORIGIN")
    if not origin:
        pytest.skip("Select a disposable loopback S3 test server explicitly")
    parsed = urlsplit(origin)
    if not parsed.port or origin != f"http://127.0.0.1:{parsed.port}":
        pytest.fail("Expected only an explicit loopback S3 origin")
    bucket = f"vf-integration-{uuid.uuid4().hex}"
    credentials = {"aws_access_key_id": "rustfsadmin", "aws_secret_access_key": "rustfsadmin"}
    with closing(boto3.client("s3", endpoint_url=origin, region_name="us-east-1", **credentials,
                              config=Config(signature_version="s3v4", proxies={}, s3={"addressing_style": "path"}))) as client:
        # Inject local HTTP transport only after validating the production settings contract.
        settings = VisionFlowObjectStorageSettings(origin.replace("http://", "https://", 1), bucket,
                                                   credentials["aws_access_key_id"], credentials["aws_secret_access_key"],
                                                   "us-east-1")
        adapter = S3CompatibleObjectStorage(settings)
        adapter._client.close()
        adapter._client = client
        client.create_bucket(Bucket=bucket)
        try:
            with _http_runtime(remote_pg_engine, tmp_path, monkeypatch, ArtifactStorage(adapter)) as runtime:
                yield runtime
        finally:
            _delete_fixture_bucket(client, bucket)


def _delete_fixture_bucket(client, bucket):
    prefix = "vf-integration-"
    assert bucket == prefix + uuid.UUID(hex=bucket.removeprefix(prefix)).hex
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket):
        for item in page.get("Contents", []):
            client.delete_object(Bucket=bucket, Key=item["Key"])
    client.delete_bucket(Bucket=bucket)


def make_run(runtime, *, editorial=False):
    renderer = CanonicalFFmpegRenderer()
    video = runtime.tmp / "source.mp4"
    voice = runtime.tmp / "voice.wav"
    subprocess.run([renderer.ffmpeg_bin, "-y", "-f", "lavfi", "-i", "testsrc2=size=360x640:rate=30:duration=2",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)], check=True, capture_output=True)
    subprocess.run([renderer.ffmpeg_bin, "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                    str(voice)], check=True, capture_output=True)
    run_id = "run_remote_" + uuid.uuid4().hex[:10]
    shot = ShotPlan(shot_id="shot_1", asset_id="test_moving_source", media_url=str(video), duration_sec=2,
                    timeline_end=2, visual_role="HOOK", match_score=1)
    scene = ScenePlan(scene_id="scene_1", narration="Integration test narration", shots=[shot],
                      audio_file_path=str(voice), duration_seconds=2, actual_duration_seconds=2, timeline_end=2)
    plan = EditorPlan(plan_id="plan_" + run_id, run_id=run_id, plan_type="FINAL", is_render_ready=True,
                      scenes=[scene], duration_seconds=2, total_duration_sec=2,
                      audio_track=AudioTrackPlan(clips=[AudioClipPlan(clip_id="voice_1", file_path=str(voice), duration_sec=2)]))
    run = ProductionRun(id=run_id, request=AutoVideoRequest(request_id=run_id, instruction="Test"), editor_plan=plan)
    if editorial:
        run.request.overrides["editorial_schedule"] = True
    spec = render_handoff.build_spec(plan, run_id, strict_inputs=True)
    spec.width, spec.height = 360, 640
    with Session(runtime.engine) as session:
        job = enqueue_remote_render(run, session=session, storage=runtime.storage, spec=spec)
        job_id = job.id
    return run, job_id, video, voice


def config(runtime, worker="desktop-a", token=TOKEN_A):
    return WorkerConfig(api_base_url=runtime.base, worker_id=worker, worker_token=token,
                        work_dir=runtime.tmp / worker, heartbeat_seconds=.25, poll_seconds=.1,
                        allow_loopback_http=True)


def headers(worker="desktop-a", token=TOKEN_A):
    return {"Authorization": f"Bearer {token}", "X-VisionFlow-Worker-ID": worker}


def test_s3_presigned_roundtrip_from_windows_worker_to_playback(s3_runtime, monkeypatch):
    from worker.remote_render_worker import WorkerError

    runtime = s3_runtime
    run, job_id, video, voice = make_run(runtime)
    video.unlink()
    voice.unlink()
    worker = RemoteRenderWorker(config(runtime))
    upload = worker.client.upload

    def lose_upload_response(authorization, output):
        upload(authorization, output)
        raise WorkerError("UPLOAD_FAILED")

    monkeypatch.setattr(worker.client, "upload", lose_upload_response)
    try:
        with pytest.raises(WorkerError, match="UPLOAD_FAILED"):
            worker.run_once()
    finally:
        worker.shutdown()
    state_path = worker.config.work_dir / "jobs" / str(job_id) / "state.json"
    assert json.loads(state_path.read_text())["phase"] == "UPLOAD_PENDING"

    worker = RemoteRenderWorker(config(runtime))
    monkeypatch.setattr(worker, "_render", lambda _: pytest.fail("Existing MP4 must be reused"))
    monkeypatch.setattr(worker.client, "upload", lambda *_: pytest.fail("Stored MP4 must not be uploaded again"))
    try:
        assert worker.run_once()
    finally:
        worker.shutdown()
    with Session(runtime.engine) as session:
        job = session.get(RenderJob, job_id)
        assert (job.status, job.attempt) == ("COMPLETED", 1), job.error_code
        restored = load_remote_run(run.id, session)
        artifact = restored.render_artifact
        assert artifact.storage_ref == job.output_artifact_ref
        assert runtime.storage.metadata(artifact.storage_ref)["Metadata"]["sha256"] == artifact.checksum_sha256
    endpoint = runtime.base + f"/api/v1/production/runs/{run.id}/video"
    preview = requests.get(endpoint, headers={"Range": "bytes=0-31"}, timeout=10)
    assert preview.status_code == 206 and len(preview.content) == 32
    full = requests.get(endpoint, timeout=10)
    assert full.status_code == 200
    assert full.content[:32] == preview.content
    accepted = runtime.tmp / "s3-playback.mp4"
    accepted.write_bytes(full.content)
    assert sha256_file(accepted) == artifact.checksum_sha256
    probe = CanonicalFFmpegRenderer().probe(accepted)
    assert probe.has_audio and probe.has_video
    if os.getenv("VISIONFLOW_RUN_S3_BROWSER") == "1":
        _exercise_browser_playback(runtime, run.id, artifact.checksum_sha256)
    _restore_verified_s3_export(runtime, run.id, artifact, endpoint, accepted)


def _restore_verified_s3_export(runtime, run_id, artifact, endpoint, backup_path):
    """Read the same database receipt while pointing at a fresh fixture bucket."""
    adapter = runtime.storage.adapter
    source_settings = adapter._settings
    client = adapter._client
    bucket = f"vf-integration-{uuid.uuid4().hex}"
    client.create_bucket(Bucket=bucket)
    try:
        adapter._settings = replace(source_settings, bucket=bucket)
        playback_endpoint = endpoint.removesuffix("/video") + "/playback"
        assert requests.get(playback_endpoint, timeout=10).status_code == 503

        # Bytes alone are insufficient: restore the object with its checksum metadata.
        client.upload_file(str(backup_path), bucket, artifact.storage_ref, ExtraArgs={"ContentType": "video/mp4"})
        assert requests.get(playback_endpoint, timeout=10).status_code == 503
        receipt = runtime.storage.put_file(artifact.storage_ref, backup_path, "video/mp4")
        assert receipt["checksum_sha256"] == artifact.checksum_sha256
        playback = requests.get(playback_endpoint, timeout=10)
        assert playback.status_code == 200
        assert f"/{bucket}/" in urlsplit(playback.json()["playback_url"]).path
        response = requests.get(endpoint, timeout=10)
        assert response.status_code == 200 and response.content == backup_path.read_bytes()
        reloaded = requests.get(runtime.base + f"/api/v1/production/runs/{run_id}", timeout=10).json()
        assert reloaded["render_artifact"]["checksum_sha256"] == artifact.checksum_sha256
    finally:
        adapter._settings = source_settings
        _delete_fixture_bucket(client, bucket)


def _exercise_browser_playback(runtime, run_id, checksum):
    from fastapi.responses import FileResponse, HTMLResponse
    from playwright.sync_api import expect, sync_playwright

    frontend = Path(__file__).resolve().parents[2] / "VisionFlow_Client"
    bundle = runtime.tmp / "playback-browser.js"
    entry = """
import React from 'react';
import { createRoot } from 'react-dom/client';
import { FinalPlayback } from './src/features/auto-production/components/ReviewMedia';
const { runId, checksum } = document.getElementById('root').dataset;
createRoot(document.getElementById('root')).render(<FinalPlayback runId={runId} artifactKey={checksum}
  hasArtifact status="NEEDS_REVIEW" />);
"""
    env_define = json.dumps({"VITE_VISIONFLOW_API_URL": runtime.base + "/api/v1"})
    build = subprocess.run(["node", str(frontend / "node_modules/esbuild/bin/esbuild"),
                            "--loader=tsx", "--bundle", "--format=iife", "--jsx=automatic",
                            "--define:import.meta.env=" + env_define, "--outfile=" + str(bundle)],
                           cwd=frontend, input=entry, text=True, capture_output=True, timeout=40)
    assert build.returncode == 0, build.stderr

    @runtime.app.get("/fixture-browser")
    def browser_page():
        return HTMLResponse(f'<meta charset="utf-8"><div id="root" data-run-id="{run_id}" '
                            f'data-checksum="{checksum}"></div><script src="/fixture-browser.js"></script>')

    @runtime.app.get("/fixture-browser.js")
    def browser_script():
        return FileResponse(bundle, media_type="application/javascript")

    storage_origin = os.environ["VISIONFLOW_TEST_S3_ORIGIN"]
    with sync_playwright() as playwright:
        executable = os.getenv("VISIONFLOW_TEST_BROWSER_EXECUTABLE")
        with closing(playwright.chromium.launch(executable_path=executable)) as browser:
            page = browser.new_page()
            claims = base64.urlsafe_b64encode(json.dumps({"org_id": str(uuid.uuid4()), "sub": "browser-fixture",
                                                         "exp": int(time.time()) + 300}).encode()).decode().rstrip("=")
            page.add_init_script(f"localStorage.setItem('agentbot.access_token', 'fixture.{claims}.offline-only');")
            storage_responses = []
            storage_requests = []

            def allow_fixture_requests(route):
                url = route.request.url
                if url.startswith(storage_origin + "/"):
                    storage_requests.append(route.request.all_headers())
                if url.startswith((runtime.base + "/", storage_origin + "/")):
                    route.continue_()
                else:
                    route.abort()

            page.route("**/*", allow_fixture_requests)
            page.on("response", lambda response: storage_responses.append(response.status)
                    if response.url.startswith(storage_origin + "/") else None)
            page.goto(runtime.base + "/fixture-browser")
            video = page.locator("video")
            expect(video).to_be_visible(timeout=15_000)
            page.wait_for_function("document.querySelector('video')?.readyState >= 2")
            assert video.evaluate("video => [video.videoWidth, video.videoHeight]") == [360, 640]
            video.evaluate("async video => { video.muted = true; await video.play(); }")
            page.wait_for_function("document.querySelector('video').currentTime > 0.15")
            video.evaluate("video => { video.pause(); video.currentTime = video.duration * 0.75; }")
            page.wait_for_function("""() => {
                const video = document.querySelector('video');
                return !video.seeking && !video.error && video.currentTime >= video.duration * 0.7;
            }""")
            assert 206 in storage_responses
            assert storage_requests and all("authorization" not in headers and "x-organization-id" not in headers
                                            for headers in storage_requests)


def test_real_ffmpeg_vertical_slice_and_completion_replay(http_runtime, monkeypatch):
    runtime = http_runtime
    run, job_id, video, voice = make_run(runtime)
    with Session(runtime.engine) as session:
        job = session.get(RenderJob, job_id)
        assert job.status == "WAITING_FOR_WORKER"
        manifest_json = json.dumps(job.render_spec_json["manifest"])
        assert str(video) not in manifest_json and "download_url" not in manifest_json
        assert len(PortableRenderManifest.model_validate(job.render_spec_json["manifest"]).artifacts) == 2
    # Prove that the worker is not sharing the producer's input files.
    video.unlink()
    voice.unlink()
    runtime.engine.dispose()
    worker = RemoteRenderWorker(config(runtime))
    from production.quality_orchestrator import quality_orchestrator
    actual_qc = quality_orchestrator.run_post_render_qc
    qc_calls = []
    qc_started = threading.Event()
    qc_continue = threading.Event()
    heartbeat_during_qc = threading.Event()
    original_heartbeat = worker.client.heartbeat

    def observe_heartbeat(job=None):
        verifying = job and qc_started.is_set() and not qc_continue.is_set()
        result = original_heartbeat(job)
        if verifying and result.get("status") == "ONLINE":
            heartbeat_during_qc.set()
        return result

    monkeypatch.setattr(worker.client, "heartbeat", observe_heartbeat)

    def counted_qc(*args, **kwargs):
        qc_calls.append(1)
        qc_started.set()
        assert qc_continue.wait(timeout=15)
        return actual_qc(*args, **kwargs)
    monkeypatch.setattr(quality_orchestrator, "run_post_render_qc", counted_qc)
    completion_payloads = []
    original = worker.client.complete_job
    def capture(job, payload):
        completion_payloads.append((dict(job), dict(payload)))
        another = WorkerHttpClient(config(runtime))
        with ThreadPoolExecutor(max_workers=1) as pool:
            one = pool.submit(original, job, payload)
            assert qc_started.wait(timeout=15)
            try:
                assert heartbeat_during_qc.wait(timeout=5)
                url = runtime.base + "/api/v1/render-workers"
                duplicate = requests.post(url + f"/jobs/{job['job_id']}/complete", headers=headers(),
                                          json={"attempt": job["attempt"], **payload}, timeout=3)
                assert duplicate.status_code == 503 and duplicate.headers["Retry-After"] == "2"
            finally:
                qc_continue.set()
            result = one.result(timeout=15)
            assert result == another.complete_job(job, payload)
            return result
    worker.client.complete_job = capture
    try:
        assert worker.run_once()
        assert not worker.run_once()
    finally:
        worker.shutdown()
    with Session(runtime.engine) as session:
        job = session.get(RenderJob, job_id)
        assert job.status == "COMPLETED", job.error_code
        restored = load_remote_run(run.id, session)
        assert restored.status.value == "NEEDS_REVIEW", restored.quality_report
        assert restored.quality_report.score is None
        assert {'visual', 'content', 'rights', 'story'}.issubset(restored.quality_report.details['incomplete_axes'])
        assert restored.quality_report.blocker_count == 0
        assert "technical" in restored.quality_report.evaluated_axes
        assert restored.render_artifact.internal_file_path is None
        assert restored.render_artifact.storage_ref == job.output_artifact_ref
        assert job.output_artifact_ref.startswith("visionflow/production/outputs/")
        qc_id = restored.quality_report.report_id
    assert runtime.storage.gets == 2 and runtime.storage.puts == 1
    assert len(completion_payloads) == 1
    job, payload = completion_payloads[0]
    replay = original(job, payload)
    assert replay["qc_report_id"] == qc_id
    assert len(qc_calls) == 1
    bad = dict(payload, checksum_sha256="f" * 64)
    response = requests.post(runtime.base + f"/api/v1/render-workers/jobs/{job_id}/complete",
                             headers=headers(), json={"attempt": job["attempt"], **bad})
    assert response.status_code == 422
    # Browser projection survives discarding local run cache/files.
    runs = importlib.import_module("production.repositories.run_repository")
    runs.run_repository._runs.clear()
    for local in runs.STORAGE_DIR.glob("*.json"):
        local.unlink()
    response = requests.get(runtime.base + f"/api/v1/production/runs/{run.id}")
    assert response.json()["status"] == "NEEDS_REVIEW"
    output = requests.get(runtime.base + f"/api/v1/production/runs/{run.id}/video", allow_redirects=True)
    assert output.status_code == 200 and len(output.content) > 16384
    final = runtime.tmp / "verified-final.mp4"
    final.write_bytes(output.content)
    probe = CanonicalFFmpegRenderer().probe(final)
    assert probe.has_audio and probe.has_video and abs(probe.duration_seconds - 2) <= .1
    assert (probe.width, probe.height, probe.fps) == (360, 640, 30)
    # A still-valid old presigned PUT cannot mutate the promoted final artifact.
    runtime.storage.objects[payload["storage_ref"]] = (b"late overwrite", {"sha256": payload["checksum_sha256"]})
    safe_output = requests.get(runtime.base + f"/api/v1/production/runs/{run.id}/video")
    assert safe_output.content == output.content
    playback_endpoint = runtime.base + f"/api/v1/production/runs/{run.id}/playback"
    assert requests.get(playback_endpoint).status_code == 200
    storage_ref = restored.render_artifact.storage_ref
    accepted, metadata = runtime.storage.objects[storage_ref]
    runtime.storage.objects[storage_ref] = (accepted, {**metadata, "sha256": "f" * 64})
    assert requests.get(playback_endpoint).status_code == 503
    assert requests.get(playback_endpoint.removesuffix("/playback") + "/video").status_code == 503


@pytest.mark.parametrize("revise_during_review", [False, True])
def test_narration_after_render_commit_and_expired_lease(http_runtime, monkeypatch, revise_during_review):
    from app.application import render_narration

    runtime = http_runtime
    monkeypatch.setenv("VISIONFLOW_LOCAL_NARRATION_MODEL", str(runtime.tmp / "model"))
    run, job_id, _, _ = make_run(runtime, editorial=True)
    worker = RemoteRenderWorker(config(runtime))
    try:
        assert worker.run_once()
    finally:
        worker.shutdown()

    with Session(runtime.engine) as db:
        job = db.get(RenderJob, job_id)
        assert job.status == "COMPLETED"
        pending = job.render_spec_json["narration_review_work"]
        assert pending["state"] == "pending"
        response = requests.get(runtime.base + f"/api/v1/production/runs/{run.id}")
        assert response.status_code == 200
        assert response.json()["quality_report"]["details"]["narration_alignment"] == {"status": "PENDING"}
        job.render_spec_json = {**job.render_spec_json, "narration_review_work": {
            **pending, "state": "running", "token": "stopped-worker",
            "lease_until": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
        }}
        db.commit()

    sessions = lambda: Session(runtime.engine)
    storage = lambda: runtime.storage
    calls = []
    def recognize(path, snapshot, artifact, observations):
        assert sha256_file(path) == artifact.checksum_sha256 == observations["artifact_sha256"]
        assert not render_narration.process_one_render_narration(sessions, storage)
        with sessions() as db:
            job = db.get(RenderJob, job_id, with_for_update={"nowait": True})
            assert job.render_spec_json["narration_review_work"]["token"] != "stopped-worker"
            projected = load_remote_run(run.id, db, include_pending_narration=True)
            assert projected.quality_report.details["narration_alignment"] == {"status": "PENDING"}
            if revise_during_review:
                data = job.render_spec_json
                current = ProductionRun.model_validate(data["run_snapshot"])
                current.review_revision += 1
                job.render_spec_json = {**data, "run_snapshot": current.model_dump(mode="json")}
                db.commit()
                projected = load_remote_run(run.id, db, include_pending_narration=True)
                assert "narration_alignment" not in projected.quality_report.details
        calls.append(snapshot.review_revision)
        return {"status": "ADVISORY", "artifact_sha256": artifact.checksum_sha256}

    monkeypatch.setattr(render_narration, "inspect_narration", recognize)
    assert render_narration.process_one_render_narration(sessions, storage)
    assert len(calls) == 1
    with sessions() as db:
        restored = load_remote_run(run.id, db)
        finding = restored.quality_report.details.get("narration_alignment")
        assert finding is None if revise_during_review else finding["status"] == "ADVISORY"
        assert db.get(RenderJob, job_id).render_spec_json["narration_review_work"] == {"state": "done"}
    assert not render_narration.process_one_render_narration(sessions, storage)


def test_technical_recheck_uses_the_accepted_mp4_and_replays_committed_result(http_runtime, monkeypatch):
    from app.application import technical_recheck
    from production.quality.technical_qc import technical_qc

    runtime = http_runtime
    monkeypatch.setattr(technical_recheck, "get_artifact_storage", lambda: runtime.storage)
    run, job_id, _, _ = make_run(runtime)
    with monkeypatch.context() as failed_check:
        failed_check.setattr(technical_qc, "_inspect_audio", lambda _: None)
        worker = RemoteRenderWorker(config(runtime))
        try:
            assert worker.run_once()
        finally:
            worker.shutdown()
    base = runtime.base + f"/api/v1/production/runs/{run.id}"
    before = requests.get(base).json()
    assert before["quality_report"]["axes"]["technical"]["status"] == "NOT_EVALUATED"
    checksum = before["render_artifact"]["checksum_sha256"]
    body = {"expected_revision": before["review_revision"], "expected_quality_report_id": before["quality_report"]["report_id"],
            "expected_artifact_sha256": checksum}
    with Session(runtime.engine) as db:
        storage_ref = db.get(RenderJob, job_id).output_artifact_ref
    accepted = runtime.storage.objects[storage_ref]
    runtime.storage.objects[storage_ref] = (b"x" * len(accepted[0]), accepted[1])
    assert requests.post(base + "/technical-recheck", json=body).status_code == 409
    assert requests.get(base).json()["quality_report"]["report_id"] == body["expected_quality_report_id"]
    runtime.storage.objects[storage_ref] = accepted
    real_download = runtime.storage.download_to
    measure_calls = []

    def download_while_checking_ownership(ref, path):
        # The second HTTP request uses another connection. It must not start I/O.
        measure_calls.append(ref)
        busy = requests.post(base + "/technical-recheck", json=body, timeout=10)
        assert busy.status_code == 409 and busy.json()["detail"] == "TECHNICAL_RECHECK_BUSY"
        with Session(runtime.engine) as db:
            assert db.get(RenderJob, job_id, with_for_update={"nowait": True}) is not None
        real_download(ref, path)

    monkeypatch.setattr(runtime.storage, "download_to", download_while_checking_ownership)
    response = requests.post(base + "/technical-recheck", json=body)
    assert response.status_code == 200, response.text
    after = response.json()
    assert after["render_artifact"]["checksum_sha256"] == checksum
    assert after["quality_report"]["report_id"] != body["expected_quality_report_id"]
    assert after["quality_report"]["axes"]["technical"]["status"] == "WARN"  # 360x640 fixture
    assert after["quality_report"]["axes"]["story"] == before["quality_report"]["axes"]["story"]
    assert after["human_review"] is None and runtime.storage.puts == 1
    replay = requests.post(base + "/technical-recheck", json=body)
    assert replay.status_code == 200 and replay.json()["quality_report"] == after["quality_report"]
    assert measure_calls == [storage_ref]
    stale = requests.post(base + "/technical-recheck", json={**body, "expected_revision": body["expected_revision"] + 1})
    assert stale.status_code == 409 and stale.json()["detail"] == "STALE_TECHNICAL_RECHECK"


def test_operator_worker_status_requires_membership_and_only_returns_availability(http_runtime, monkeypatch):
    from app.domain.authorization import OrganizationRole

    runtime = http_runtime
    org = uuid.uuid4()
    runtime.app.dependency_overrides[require_identity] = lambda: SimpleNamespace(subject="operator-test", email=None)
    monkeypatch.setattr(render_workers, "SqlAlchemyOrganizationMembershipRepository", lambda _: SimpleNamespace(
        find_role=lambda subject, organization_id: OrganizationRole.PRODUCER
        if subject == "operator-test" and organization_id == org else None,
    ))
    workers = [RemoteRenderWorker(config(runtime)), RemoteRenderWorker(config(runtime, "desktop-b", TOKEN_B))]
    try:
        for worker in workers:
            worker.client.register(ffmpeg_version="verified-test")
        endpoint = runtime.base + "/api/v1/render-workers/status"
        assert requests.get(endpoint, timeout=10).status_code == 422
        assert requests.get(endpoint, headers={"X-Organization-ID": str(uuid.uuid4())}, timeout=10).status_code == 403
        response = requests.get(endpoint, headers={"X-Organization-ID": str(org)}, timeout=10)
        assert response.status_code == 200
        assert response.json() == {"configured": True, "online_count": 2}
        monkeypatch.setenv("VISIONFLOW_RENDER_JOB_BACKEND", "memory")
        assert requests.get(endpoint, headers={"X-Organization-ID": str(org)}, timeout=10).status_code == 503
    finally:
        for worker in workers:
            worker.shutdown()


def test_worker_http_auth_ownership_upload_guards_and_failure(http_runtime):
    runtime = http_runtime
    run, job_id, _, _ = make_run(runtime)
    path = runtime.base + "/api/v1/render-workers"
    assert requests.post(path + "/jobs/claim", headers=headers(token="invalid"), json={}).status_code == 401
    assert requests.post(path + "/jobs/claim", headers=headers(worker="desktop-b"), json={}).status_code == 401
    assert requests.post(runtime.base + "/api/v1/production/review", headers=headers(), json={}).status_code == 403
    assert requests.post(runtime.base + "/api/v1/production/review", headers={"Authorization": f"Bearer {TOKEN_A}"}, json={}).status_code == 403
    a, b = WorkerHttpClient(config(runtime)), WorkerHttpClient(config(runtime, "desktop-b", TOKEN_B))
    for client in (a, b):
        client.register(ffmpeg_version="verified-test")
        client.heartbeat()
    job = a.claim_job()
    assert job["job_id"] == str(job_id) and b.claim_job() is None
    lookup = a.job_status(job)
    assert lookup['lease_valid'] and lookup['status'] == 'CLAIMED'
    assert 'manifest' not in lookup and 'download_url' not in json.dumps(lookup)
    assert requests.get(path + f'/jobs/{job_id}/status?attempt=1', headers=headers('desktop-b', TOKEN_B)).status_code == 409
    assert requests.get(path + f'/jobs/{job_id}/status?attempt=2', headers=headers()).status_code == 409
    assert requests.get(path + f"/jobs/{job_id}/manifest?attempt=1", headers=headers("desktop-b", TOKEN_B)).status_code == 409
    assert requests.get(path + f"/jobs/{job_id}/manifest?attempt=2", headers=headers()).status_code == 409
    a.heartbeat(job)
    manifest = a.get_manifest(job)
    assert all(item["download_url"].startswith(runtime.base) for item in manifest["artifacts"])
    for state in ("DOWNLOADING", "RENDERING", "UPLOADING"):
        a.report_progress(job, state)
    checksum = "a" * 64
    upload = a.request_output_upload(job, checksum, 100)
    payload = {"attempt": 1, "storage_ref": upload["storage_ref"], "checksum_sha256": checksum,
               "file_size_bytes": 100, "duration_seconds": 2, "width": 360, "height": 640,
               "fps": 30, "video_codec": "h264", "audio_codec": "aac"}
    assert requests.post(path + f"/jobs/{job_id}/complete", headers=headers(), json=payload).json()["detail"] == "OUTPUT_NOT_FOUND"
    # Object metadata lies; completion must still hash the actual uploaded bytes.
    runtime.storage.objects[upload["storage_ref"]] = (b"x" * 100, {"sha256": checksum})
    assert requests.post(path + f"/jobs/{job_id}/complete", headers=headers(), json=payload).json()["detail"] == "OUTPUT_CHECKSUM_MISMATCH"
    payload["storage_ref"] = "visionflow/unrelated/output.mp4"
    assert requests.post(path + f"/jobs/{job_id}/complete", headers=headers(), json=payload).json()["detail"] == "OUTPUT_NOT_AUTHORIZED"
    assert a.fail_job(job, "RENDER_FAILED", True)["status"] == "RETRYING"
    reclaimed = b.claim_job()
    assert reclaimed["attempt"] == 2
    assert requests.get(path + f"/jobs/{job_id}/manifest?attempt=1", headers=headers()).status_code == 409


@pytest.mark.parametrize("invalidate_attempt", ["cancel", "expire"])
def test_completion_rechecks_attempt_after_downloading_output(http_runtime, monkeypatch, invalidate_attempt):
    from production.orchestrator import orchestrator
    from worker.control_plane_retry import ControlPlaneError

    runtime = http_runtime
    run, job_id, _, _ = make_run(runtime)
    worker = RemoteRenderWorker(config(runtime))
    download = runtime.storage.download_to

    def invalidate_while_downloading(ref, path):
        download(ref, path)
        if invalidate_attempt == "cancel":
            assert asyncio.run(orchestrator.cancel_run(run.id))
        else:
            with Session(runtime.engine) as session:
                job = session.get(RenderJob, job_id, with_for_update={"nowait": True})
                job.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
                session.commit()

    monkeypatch.setattr(runtime.storage, "download_to", invalidate_while_downloading)
    try:
        with pytest.raises(ControlPlaneError) as rejected:
            worker.run_once()
        assert rejected.value.status == 409
    finally:
        worker.shutdown()
    with Session(runtime.engine) as session:
        job = session.get(RenderJob, job_id)
        assert job.status == ("FAILED" if invalidate_attempt == "cancel" else "UPLOADING")
        if invalidate_attempt == "cancel":
            assert job.error_code == "RUN_CANCELLED"
            assert load_remote_run(run.id, session).status.value == "CANCELLED"
        assert job.output_artifact_ref is None
        assert "completion" not in job.render_spec_json
        assert load_remote_run(run.id, session).render_artifact is None


def test_real_uploaded_completion_ack_loss_restart_reconciles(http_runtime, monkeypatch):
    from worker.control_plane_retry import ControlPlaneError
    runtime = http_runtime
    _, job_id, _, _ = make_run(runtime)
    worker = RemoteRenderWorker(config(runtime))
    actual = worker.client.complete_job
    def lost_ack(job, payload):
        actual(job, payload)
        raise ControlPlaneError('TRANSIENT_NETWORK')
    monkeypatch.setattr(worker.client, 'complete_job', lost_ack)
    try:
        with pytest.raises(ControlPlaneError): worker.run_once()
    finally:
        worker.shutdown()
    state_path = worker.config.work_dir / 'jobs' / str(job_id) / 'state.json'
    assert json.loads(state_path.read_text())['phase'] == 'COMPLETION_UNKNOWN'
    assert (state_path.parent / 'output' / 'final.mp4').is_file()
    restarted = RemoteRenderWorker(config(runtime))
    monkeypatch.setattr(restarted, '_render', lambda _: pytest.fail('No duplicate render'))
    try:
        assert restarted.run_once()
        assert json.loads(state_path.read_text())['phase'] == 'COMPLETED'
        assert runtime.storage.puts == 1
        with Session(runtime.engine) as session:
            assert session.get(RenderJob, job_id).attempt == 1
    finally:
        restarted.shutdown()


@pytest.mark.parametrize("stored_output", ["valid", "corrupt", "persistently_corrupt"])
def test_uploaded_bytes_are_recovered_after_worker_loses_storage_response(http_runtime, monkeypatch, stored_output):
    from worker.control_plane_retry import ControlPlaneError, RetryPolicy
    from worker.remote_render_worker import WorkerError

    runtime = http_runtime
    _, job_id, _, _ = make_run(runtime)
    worker = RemoteRenderWorker(config(runtime))
    upload = worker.client.upload

    def lost_response(authorization, output):
        upload(authorization, output)
        raise WorkerError("UPLOAD_FAILED")

    monkeypatch.setattr(worker.client, "upload", lost_response)
    try:
        with pytest.raises(WorkerError, match="UPLOAD_FAILED"):
            worker.run_once()
    finally:
        worker.shutdown()
    state_path = worker.config.work_dir / "jobs" / str(job_id) / "state.json"
    state = json.loads(state_path.read_text())
    assert state["phase"] == "UPLOAD_PENDING"
    ref = state["completion"]["storage_ref"]
    data, metadata = runtime.storage.objects[ref]
    damaged = bytes([data[0] ^ 1]) + data[1:]
    if stored_output != "valid":
        runtime.storage.objects[ref] = (damaged, metadata)
    restarted = RemoteRenderWorker(config(runtime))
    now = [0.0]
    restarted.client.policy = RetryPolicy(clock=lambda: now[0], jitter=lambda: 0)
    monkeypatch.setattr(restarted, "_render", lambda _: pytest.fail("No duplicate render"))
    try:
        if stored_output == "valid":
            monkeypatch.setattr(restarted.client, "upload", lambda *_: pytest.fail("No duplicate upload"))
        else:
            with pytest.raises(WorkerError, match="UPLOAD_RETRY_REQUIRED"):
                restarted.run_once()
            checkpoint = json.loads(state_path.read_text())
            assert checkpoint["phase"] == "UPLOAD_PENDING"
            assert checkpoint["replace_rejected_upload"] is True
            assert checkpoint["upload_complete"] is False
            assert runtime.storage.puts == 1
            now[0] += restarted.client.policy.remaining()
        if stored_output == "persistently_corrupt":
            retry_upload = restarted.client.upload

            def corrupt_replacement(authorization, output):
                retry_upload(authorization, output)
                runtime.storage.objects[ref] = (damaged, metadata)

            monkeypatch.setattr(restarted.client, "upload", corrupt_replacement)
            with pytest.raises(ControlPlaneError) as rejected:
                restarted.run_once()
            assert rejected.value.detail_code == "OUTPUT_CHECKSUM_MISMATCH"
            assert runtime.storage.puts == 2
            assert json.loads(state_path.read_text())["phase"] == "RECONCILIATION_REQUIRED"
            with pytest.raises(WorkerError, match="LOCAL_STATE_REQUIRES_REVIEW"):
                restarted.run_once()
            assert runtime.storage.puts == 2
            with Session(runtime.engine) as session:
                job = session.get(RenderJob, job_id)
                assert job.status != "COMPLETED" and job.attempt == 1
            return
        assert restarted.run_once()
    finally:
        restarted.shutdown()
    assert runtime.storage.puts == (1 if stored_output == "valid" else 2)
    assert json.loads(state_path.read_text())["phase"] == "COMPLETED"
    with Session(runtime.engine) as session:
        job = session.get(RenderJob, job_id)
        assert (job.status, job.attempt) == ("COMPLETED", 1)


def test_real_render_survives_virtual_60_second_control_plane_outage(http_runtime, monkeypatch):
    from worker.control_plane_retry import ControlPlaneError, RetryPolicy
    runtime = http_runtime
    _, job_id, _, _ = make_run(runtime)
    worker = RemoteRenderWorker(config(runtime))
    now = [0.0]
    worker.client.policy = RetryPolicy(clock=lambda: now[0], jitter=lambda: 0)
    actual_render = worker._render
    def render_during_outage(spec):
        worker.client.policy.failure(ControlPlaneError('SERVER_UNAVAILABLE', status=503, retry_after=60))
        actual_render(spec)
    monkeypatch.setattr(worker, '_render', render_during_outage)
    try:
        with pytest.raises(ControlPlaneError): worker.run_once()
        state_path = worker.config.work_dir / 'jobs' / str(job_id) / 'state.json'
        assert json.loads(state_path.read_text())['phase'] == 'RENDER_OUTPUT_READY'
        assert (state_path.parent / 'output' / 'final.mp4').is_file()
        now[0] = 60
        monkeypatch.setattr(worker, '_render', lambda _: pytest.fail('Output must not be rendered twice'))
        monkeypatch.setattr(worker.client, 'fail_job', lambda *a: pytest.fail('Outage is not render failure'))
        assert worker.run_once()
        assert json.loads(state_path.read_text())['phase'] == 'COMPLETED'
        assert runtime.storage.puts == 1
    finally:
        worker.shutdown()


def test_offline_wait_restart_resume_stale_claim_and_cancellation(http_runtime):
    from production.orchestrator import orchestrator
    runtime = http_runtime
    run, job_id, _, _ = make_run(runtime)
    # No registered worker: durable wait, including resuming after backend restart.
    restored = asyncio.run(orchestrator.resume_run(run.id))
    assert restored.status.value == "WAITING_FOR_RENDER_WORKER"
    assert restored.render_artifact is None
    a, b = WorkerHttpClient(config(runtime)), WorkerHttpClient(config(runtime, "desktop-b", TOKEN_B))
    for client in (a, b):
        client.register(ffmpeg_version="verified-test")
    claimed = a.claim_job()
    with Session(runtime.engine) as session:
        session.get(RenderJob, job_id).lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        session.commit()
    reclaimed = b.claim_job()  # The real HTTP claim path runs recovery.
    assert reclaimed["job_id"] == claimed["job_id"] and reclaimed["attempt"] == 2
    assert asyncio.run(orchestrator.cancel_run(run.id))
    with Session(runtime.engine) as session:
        assert load_remote_run(run.id, session).status.value == "CANCELLED"
        assert session.get(RenderJob, job_id).retryable is False
    response = requests.get(runtime.base + f"/api/v1/render-workers/jobs/{job_id}/manifest?attempt=2",
                             headers=headers("desktop-b", TOKEN_B))
    assert response.status_code == 409
    assert b.claim_job() is None


def test_portable_boundary_all_canonical_dependencies_and_guard(http_runtime):
    from production.canonical_renderer import CanonicalRenderSpec
    from production.remote_render import build_portable_manifest
    from production.remote_manifest import materialize_spec
    runtime = http_runtime
    files = {}
    for filename in ("video.mp4", "image.png", "voice.wav", "music.mp3", "subtitles.ass"):
        path = runtime.tmp / filename
        path.write_bytes((filename * 10).encode())
        files[filename] = path
    spec = CanonicalRenderSpec(run_id="run_all_inputs", output_path=runtime.tmp / "final.mp4", duration_seconds=2,
        video_sources=[{"file_path": str(files["video.mp4"]), "duration": 1}, {"file_path": str(files["image.png"]), "duration": 1}],
        audio_sources=[str(files["voice.wav"])], bgm_path=str(files["music.mp3"]), subtitles_ass_path=str(files["subtitles.ass"]))
    manifest = build_portable_manifest(spec, uuid.uuid4(), runtime.storage)
    assert {a.role for a in manifest.artifacts} == {"VIDEO", "IMAGE", "TTS", "MUSIC", "SUBTITLE"}
    serialized = json.dumps(manifest.persisted())
    assert str(runtime.tmp) not in serialized and "download_url" not in serialized
    local = {a.artifact_id: runtime.tmp / (a.artifact_id + ".local") for a in manifest.artifacts}
    materialized = materialize_spec(manifest, local, runtime.tmp / "out.mp4")
    assert materialized.bgm_path and materialized.subtitles_ass_path and len(materialized.video_sources) == 2
    spec.audio_sources = ["C:\\missing\\tts.wav"]
    with pytest.raises(ValueError, match="REMOTE_RENDER_INPUT_NOT_PORTABLE"):
        build_portable_manifest(spec, uuid.uuid4(), runtime.storage)
    hostile = manifest.persisted()
    hostile["artifacts"][0]["storage_ref"] = "file:///tmp/source.mp4"
    with pytest.raises(ValueError):
        PortableRenderManifest.model_validate(hostile)


def test_completion_survives_short_postgres_idle_timeouts(tmp_path, monkeypatch):
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from app.infrastructure.models import RenderWorker
    from production.quality_orchestrator import quality_orchestrator
    from production.remote_render import render_completion_slot

    url = os.getenv("VISIONFLOW_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set VISIONFLOW_TEST_POSTGRES_URL to run real PostgreSQL tests")
    parsed = make_url(url)
    if parsed.get_backend_name() != "postgresql" or parsed.host not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail("Remote render tests require an explicitly configured localhost PostgreSQL database")

    schema = "vf_render_idle_" + uuid.uuid4().hex
    raw_engine = create_engine(
        url,
        pool_pre_ping=True,
        connect_args={
            "connect_timeout": 5,
            "options": "-c idle_in_transaction_session_timeout=1000 -c idle_session_timeout=1000",
        },
    )
    with raw_engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = raw_engine.execution_options(schema_translate_map={None: schema})
    try:
        RenderWorker.metadata.create_all(engine, tables=[RenderWorker.__table__, RenderJob.__table__])
        with _http_runtime(engine, tmp_path, monkeypatch, HttpObjectStorage()) as runtime:
            monkeypatch.setattr(
                render_workers,
                "render_completion_slot",
                lambda bind, job_id: render_completion_slot(bind, job_id, keepalive_seconds=0.3),
            )
            run, job_id, _, _ = make_run(runtime)
            actual_qc = quality_orchestrator.run_post_render_qc
            qc_started = threading.Event()
            qc_release = threading.Event()

            def slow_qc(*args, **kwargs):
                qc_started.set()
                assert qc_release.wait(timeout=10)
                return actual_qc(*args, **kwargs)

            monkeypatch.setattr(quality_orchestrator, "run_post_render_qc", slow_qc)

            worker = RemoteRenderWorker(config(runtime))
            original_complete = worker.client.complete_job
            duplicate_statuses = []

            def wrapped_complete(job, payload):
                with ThreadPoolExecutor(max_workers=1) as pool:
                    fut = pool.submit(original_complete, job, payload)
                    assert qc_started.wait(timeout=15)
                    try:
                        # Sleep longer than both idle_in_transaction_session_timeout (1000ms)
                        # and idle_session_timeout (1000ms) while keeping lock alive.
                        time.sleep(1.6)
                        dup = requests.post(
                            runtime.base + f"/api/v1/render-workers/jobs/{job['job_id']}/complete",
                            headers={"Authorization": f"Bearer {TOKEN_A}", "X-VisionFlow-Worker-ID": "desktop-a"},
                            json={"attempt": job["attempt"], **payload},
                            timeout=5,
                        )
                        duplicate_statuses.append((dup.status_code, dup.headers.get("Retry-After")))
                    finally:
                        qc_release.set()
                    return fut.result(timeout=15)

            worker.client.complete_job = wrapped_complete
            try:
                assert worker.run_once()
            finally:
                worker.shutdown()

            assert duplicate_statuses == [(503, "2")]
            with Session(engine) as session:
                job = session.get(RenderJob, job_id)
                assert job.status == "COMPLETED", job.error_code
                assert job.output_artifact_ref
            with render_completion_slot(engine, job_id, keepalive_seconds=0.3) as reacquired:
                assert reacquired is True
    finally:
        with raw_engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        raw_engine.dispose()
