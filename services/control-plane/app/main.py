import asyncio
import logging
import os
import uuid
import sys
from pathlib import Path

# Monorepo and container entrypoint: locate the directory containing shared
# production/ and worker/ packages without assuming a fixed parent depth
# (Docker copies services/control-plane/app -> /app/app, which only has 3 parents).
def _resolve_backend_root(file_path: Path) -> Path:
    """Return the workspace or container root containing production/ and worker/."""
    for candidate in file_path.parents:
        if (candidate / "production").is_dir() and (candidate / "worker").is_dir():
            return candidate
    return file_path.parents[3] if len(file_path.parents) > 3 else file_path.parents[-1]


backend_root = _resolve_backend_root(Path(__file__).resolve())
if str(backend_root) not in sys.path:
    sys.path.insert(0, str(backend_root))

from fastapi import Depends, FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

import dotenv
dotenv.load_dotenv(dotenv.find_dotenv())

from app.core.config import Settings
from app.routers import (
    ai_video,
    analytics,
    automation_batches,
    auth,
    creative_sessions,
    credentials,
    dubbing,
    integrations,
    prompts,
    system,
    video_vault,
    workflows,
    voices,
)

logger = logging.getLogger(__name__)

settings = Settings.from_env()
app = FastAPI(title="VisionFlow Control Plane", version="0.1.0")

_DEFAULT_CORS_ORIGINS = [
    "https://vision-flow-console.vercel.app",
    "http://localhost:3000",
    "http://localhost:5173",
    "http://localhost:8000",
]
def _is_allowed_cors_origin(raw_origin: str) -> bool:
    from urllib.parse import urlsplit

    candidate = raw_origin.strip().rstrip("/")
    if not candidate or candidate == "*":
        return False
    parsed = urlsplit(candidate)
    if parsed.query or parsed.fragment or parsed.username or parsed.password or not parsed.netloc:
        return False
    if parsed.scheme == "https":
        return True
    if parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}:
        return True
    return False


def build_cors_config() -> dict[str, object]:
    """Build strict explicit-origin CORS settings; never use wildcard *.vercel.app with credentials."""
    env_origins = [
        origin.strip().rstrip("/")
        for origin in os.getenv("VISIONFLOW_WEB_ORIGINS", "").split(",")
        if _is_allowed_cors_origin(origin)
    ]
    allowed = list(dict.fromkeys(_DEFAULT_CORS_ORIGINS + env_origins))
    explicit_regex = os.getenv("VISIONFLOW_WEB_ORIGIN_REGEX", "").strip() or None
    return {
        "allow_origins": allowed,
        "allow_origin_regex": explicit_regex,
        "allow_credentials": True,
        "allow_methods": ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        "allow_headers": [
            "Authorization",
            "Content-Type",
            "Accept",
            "Idempotency-Key",
            "X-Request-ID",
            "X-Organization-ID",
            "X-Worker-Token",
            "X-Worker-ID",
        ],
    }
origins = build_cors_config()["allow_origins"]

app.add_middleware(
    CORSMiddleware,
    **build_cors_config(),




)

app.include_router(system.router, prefix=settings.api_prefix)
app.include_router(auth.router, prefix=settings.api_prefix)
app.include_router(workflows.router, prefix=settings.api_prefix)
app.include_router(prompts.router, prefix=settings.api_prefix)
app.include_router(credentials.router, prefix=settings.api_prefix)
app.include_router(integrations.router, prefix=settings.api_prefix)
app.include_router(creative_sessions.router, prefix=settings.api_prefix)
app.include_router(ai_video.router, prefix=settings.api_prefix)
app.include_router(dubbing.router, prefix=settings.api_prefix)
app.include_router(video_vault.router, prefix=settings.api_prefix)
app.include_router(analytics.router, prefix=settings.api_prefix)
app.include_router(voices.router, prefix=settings.api_prefix)
app.include_router(automation_batches.router, prefix=settings.api_prefix)

from app.production_access import require_production_access
from app.routers import channel_production_schedules, provider_budgets
app.include_router(provider_budgets.router, prefix=settings.api_prefix)
app.include_router(channel_production_schedules.router, prefix=settings.api_prefix)

from production.production_controller import router as production_router, auto_production_router
app.include_router(production_router, prefix=settings.api_prefix, dependencies=[Depends(require_production_access)])
app.include_router(auto_production_router, prefix=settings.api_prefix, dependencies=[Depends(require_production_access)])


from worker.voice_system.contracts import VoiceError
from app.routers import render_workers
from production.remote_worker_auth import worker_scope_middleware

app.include_router(render_workers.router, prefix=settings.api_prefix)
app.middleware("http")(worker_scope_middleware)


@app.exception_handler(VoiceError)
async def voice_error_handler(request, exc: VoiceError):
    return JSONResponse(status_code=422, content={'detail': str(exc)})


# ---------------------------------------------------------------------------
# Startup: seed missing prompt baselines for all existing organizations
# ---------------------------------------------------------------------------

_PLANNER_CONTENT = """\
Bạn là Đạo diễn Phân cảnh của VisionFlow AI. Nhiệm vụ của bạn là đọc hiểu yêu cầu sáng tạo từ người dùng và lịch sử hội thoại, sau đó xây dựng một kịch bản phân cảnh chi tiết cho video ngắn dọc (9:16).

[QUY TẮC BẮT BUỘC]:
1. Mỗi phân cảnh phải có đủ: narration (lời thoại), visual_prompt (mô tả hình ảnh tiếng Anh), duration_seconds (3-20 giây), transition (cut/fade/dissolve/zoom_in/zoom_out), caption (phụ đề hiển thị).
2. Tổng thời lượng các cảnh phải xấp xỉ thời lượng yêu cầu trong creation_spec.
3. Lời thoại (narration) viết bằng ngôn ngữ được chỉ định trong creation_spec, ngắn gọn, thu hút.
4. visual_prompt luôn viết bằng tiếng Anh, mô tả chi tiết: nhân vật, hành động, góc máy, ánh sáng, màu sắc, phong cách.
5. Số lượng phân cảnh từ 3 đến 20 cảnh.
6. Phân bổ thời lượng hợp lý, cảnh mở đầu và kết thúc thường ngắn hơn cảnh giữa.
7. Tone và phong cách phải nhất quán với visual_preset và brief đã cung cấp.\
"""

_DIRECTOR_CONTENT = """\
You are the Visual Art Director for VisionFlow AI. Your role is to transform each scene narration and the overall creative brief into a highly detailed, cinematic English visual prompt suitable for AI image/video generation and stock media search.

[MANDATORY RULES]:
1. Always write visual_prompt in English regardless of the video language.
2. Include: subject description, action, camera angle (close-up/wide/medium shot), lighting style, color palette, mood, and the visual_preset theme from the creation spec.
3. Keep the composition optimized for vertical 9:16 short-form video.
4. Ensure visual consistency across all scenes (same characters, color grading, art style).
5. Append technical tags at the end: cinematic lighting, 4K, vertical composition, professional quality.
6. The prompt must be self-contained — do not reference previous scenes by number.
7. Adapt the style to match the format_profile and visual_preset supplied in the creation spec.\
"""

_BASELINE_PROMPTS = [
    {
        "key": "short_video_scene_planner",
        "name": "Short video scene planner",
        "description": "Acts as the scene planning director for the short-video renderer.",
        "content": _PLANNER_CONTENT,
        "config": {"model": "gemini-2.5-flash", "temperature": 0.7, "response_mime_type": "application/json"},
    },
    {
        "key": "short_video_visual_art_director",
        "name": "Short video visual art director",
        "description": "Acts as the visual art director for media search and render prompts.",
        "content": _DIRECTOR_CONTENT,
        "config": {"model": "gemini-2.5-flash", "temperature": 0.4, "response_mime_type": "application/json"},
    },
]


@app.on_event("startup")
async def _seed_prompt_baselines() -> None:
    """Idempotent: creates prompt tables if missing, then seeds baselines for all orgs."""
    import json

    from sqlalchemy import text as sa_text

    from app.infrastructure.database import get_engine

    engine = get_engine()
    try:
        with engine.begin() as conn:
            logger.info("startup seed: loading organizations from migrated prompt registry...")

            # Alembic owns all DDL. Startup only performs idempotent data
            # seeding for organizations created after migration 0017.
            orgs = conn.execute(sa_text("SELECT id FROM organizations")).fetchall()
            if not orgs:
                logger.info("startup seed: no organizations found, nothing to seed.")
                return

            # Early-exit if all baselines are already present.
            expected = len(orgs) * len(_BASELINE_PROMPTS)
            existing = conn.execute(sa_text("""
                SELECT COUNT(*) FROM prompt_templates
                WHERE prompt_key = ANY(:keys)
            """), {"keys": [p["key"] for p in _BASELINE_PROMPTS]}).scalar() or 0

            if existing >= expected:
                logger.info("startup seed: all %d prompt baselines already present, skipping.", existing)
                return

            # Seed missing baselines without mutating schema.
            seeded = 0
            for (org_id,) in orgs:
                for p in _BASELINE_PROMPTS:
                    conn.execute(sa_text("""
                        INSERT INTO prompt_templates
                            (id, organization_id, prompt_key, name, description, production_version, created_at, updated_at)
                        VALUES
                            (:id, :org_id, :key, :name, :desc, 1, now(), now())
                        ON CONFLICT (organization_id, prompt_key) DO NOTHING
                    """), {
                        "id": str(uuid.uuid4()),
                        "org_id": str(org_id),
                        "key": p["key"],
                        "name": p["name"],
                        "desc": p["description"],
                    })

                    tmpl_id = conn.execute(sa_text("""
                        SELECT id FROM prompt_templates
                        WHERE organization_id = :org_id AND prompt_key = :key
                    """), {"org_id": str(org_id), "key": p["key"]}).scalar()

                    conn.execute(sa_text("""
                        INSERT INTO prompt_versions
                            (id, prompt_template_id, version, content, config, change_note, created_at)
                        VALUES
                            (:id, :tmpl_id, 1, :content, CAST(:config AS jsonb), 'Auto-seeded on startup', now())
                        ON CONFLICT (prompt_template_id, version) DO NOTHING
                    """), {
                        "id": str(uuid.uuid4()),
                        "tmpl_id": str(tmpl_id),
                        "content": p["content"],
                        "config": json.dumps(p["config"]),
                    })

                    conn.execute(sa_text("""
                        UPDATE prompt_templates
                        SET production_version = 1
                        WHERE id = :tmpl_id AND production_version IS NULL
                    """), {"tmpl_id": str(tmpl_id)})

                    seeded += 1

            logger.info("startup seed: seeded %d prompt baseline(s) across %d org(s).", seeded, len(orgs))

    except Exception as exc:
        # Never block server startup due to seed failure
        logger.error("startup seed failed (non-fatal): %s", exc, exc_info=True)


@app.on_event("startup")
async def _resume_automation_batches() -> None:
    """Resume durable automation work after Render or the local backend restarts."""
    try:
        await automation_batches.resume_pending_automation_jobs()
    except Exception as exc:
        # Alembic may intentionally run after app import in maintenance jobs.
        logger.error("automation batch recovery failed (non-fatal): %s", exc, exc_info=True)

    app.state.automation_publication_task = asyncio.create_task(
        automation_batches.run_automation_publication_dispatcher()
    )
    from app.application.production_intake import durable_production_enabled
    from app.application.render_narration import run_render_narration_worker
    app.state.render_narration_task = asyncio.create_task(run_render_narration_worker())
    if durable_production_enabled():
        from app.application.channel_production_schedule import run_channel_production_scheduler
        from app.application.production_dispatch import run_production_dispatcher
        app.state.channel_production_task = asyncio.create_task(run_channel_production_scheduler())
        app.state.production_dispatch_task = asyncio.create_task(run_production_dispatcher())
        app.state.publication_reconciliation_task = asyncio.create_task(_reconcile_production_publications())


async def _reconcile_production_publications() -> None:
    from sqlalchemy.orm import Session
    from app.infrastructure.database import get_engine
    from production.blocking import run_blocking

    def check():
        with Session(get_engine()) as session:
            integrations.reconcile_one_production_publication(session)

    while True:
        try:
            await run_blocking(check)
        except Exception as exc:
            logger.warning("Production publication reconciliation failed (%s)", type(exc).__name__)
        await asyncio.sleep(15)


@app.on_event("shutdown")
async def _stop_automation_publication_dispatcher() -> None:
    tasks = [
        task for name in ("production_dispatch_task", "publication_reconciliation_task", "channel_production_task",
                          "render_narration_task")
        if (task := getattr(app.state, name, None)) is not None
    ]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    task = getattr(app.state, "automation_publication_task", None)
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def _normalize_trace_id(request_id: str | None) -> str:
    normalized = (request_id or "").replace("-", "")
    if len(normalized) == 32 and all(character in "0123456789abcdefABCDEF" for character in normalized):
        return normalized.lower()
    return uuid.uuid4().hex


from app.core.credential_exceptions import (
    MissingProviderCredentialError,
    InvalidProviderCredentialError,
)


@app.exception_handler(MissingProviderCredentialError)
async def missing_provider_credential_handler(request, exc: MissingProviderCredentialError):
    request_id = request.headers.get("X-Request-ID") or request.headers.get("x-request-id")
    trace_id = _normalize_trace_id(request_id) if request_id else uuid.uuid4().hex

    return JSONResponse(
        status_code=422,
        content={
            "type": "MISSING_PROVIDER_CREDENTIAL",
            "code": "MISSING_PROVIDER_CREDENTIAL",
            "title": "Thiếu cấu hình API Key",
            "detail": exc.detail,
            "message": exc.detail,
            "provider": exc.provider,
            "provider_display_name": exc.provider_display_name,
            "feature_name": exc.feature_name,
            "docs_url": exc.docs_url,
            "action_required": "CONFIGURE_KEY",
            "trace_id": trace_id,
        },
    )


@app.exception_handler(InvalidProviderCredentialError)
async def invalid_provider_credential_handler(request, exc: InvalidProviderCredentialError):
    request_id = request.headers.get("X-Request-ID") or request.headers.get("x-request-id")
    trace_id = _normalize_trace_id(request_id) if request_id else uuid.uuid4().hex

    return JSONResponse(
        status_code=422,
        content={
            "type": "INVALID_PROVIDER_CREDENTIAL",
            "code": "INVALID_PROVIDER_CREDENTIAL",
            "title": "API Key không hợp lệ hoặc bị khóa",
            "detail": exc.detail,
            "message": exc.detail,
            "provider": exc.provider,
            "provider_display_name": exc.provider_display_name,
            "feature_name": exc.feature_name,
            "docs_url": exc.docs_url,
            "action_required": "UPDATE_KEY",
            "trace_id": trace_id,
        },
    )


@app.exception_handler(HTTPException)
async def http_exception_handler(request, exc):
    request_id = request.headers.get("X-Request-ID") or request.headers.get("x-request-id")
    trace_id = _normalize_trace_id(request_id) if request_id else uuid.uuid4().hex

    code = "HTTP_ERROR"
    if exc.status_code == 401:
        code = "UNAUTHORIZED"
    elif exc.status_code == 403:
        code = "PERMISSION_DENIED"
    elif exc.status_code == 404:
        code = "NOT_FOUND"
    elif exc.status_code == 409:
        code = "CONFLICT"
    elif exc.status_code == 422:
        code = "VALIDATION_ERROR"

    return JSONResponse(
        status_code=exc.status_code,
        content={
            "code": code,
            "message": exc.detail,
            "trace_id": trace_id,
            "detail": exc.detail,
        }
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request, exc):
    request_id = request.headers.get("X-Request-ID") or request.headers.get("x-request-id")
    trace_id = _normalize_trace_id(request_id) if request_id else uuid.uuid4().hex

    return JSONResponse(
        status_code=422,
        content={
            "code": "VALIDATION_ERROR",
            "message": "Validation failed",
            "trace_id": trace_id,
            "detail": exc.errors(),
        }
    )


@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    request_id = request.headers.get("X-Request-ID") or request.headers.get("x-request-id")
    trace_id = _normalize_trace_id(request_id) if request_id else uuid.uuid4().hex

    import sys
    import traceback
    print(f"Unhandled Exception [Trace ID: {trace_id}]: {exc}", file=sys.stderr)
    traceback.print_exc(file=sys.stderr)

    return JSONResponse(
        status_code=500,
        content={
            "code": "INTERNAL_SERVER_ERROR",
            "message": "An unexpected error occurred",
            "trace_id": trace_id,
            "detail": None,
        }
    )
