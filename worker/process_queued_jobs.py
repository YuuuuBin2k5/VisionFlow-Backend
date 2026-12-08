"""
Process Queued Jobs — Support both PostgreSQL (Control Plane) and MySQL (Legacy)
================================================================================
Tự động tìm kiếm các job lồng tiếng AI hoặc công việc render đang chờ trong DB
và tiến hành render tự động trên GitHub Actions runner.
"""
import asyncio
import json
import os
import sys
from pathlib import Path

WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

# No provider credential hydration at import or process startup. Legacy jobs
# must acquire authoritative organization/execution context before guarded text
# generation; queue/environment fields cannot grant that authority.


def process_postgresql_jobs() -> int:
    """Quét PostgreSQL (Control Plane DB) tìm các WorkflowRun thuộc loại AI Dubbing cần render."""
    db_url = os.getenv("DATABASE_URL")
    if not db_url:
        print("[ProcessQueuedJobs] DATABASE_URL not configured.")
        return 0

    try:
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session
        # Import models từ control-plane
        cp_path = WORKSPACE_ROOT / "services" / "control-plane"
        if str(cp_path) not in sys.path:
            sys.path.insert(0, str(cp_path))
        from app.core.dubbing_claim import claim_next_dubbing_workflow
        from app.infrastructure.models import VideoProject
    except Exception as err:
        print(f"[ProcessQueuedJobs] SQLAlchemy/Models import error: {err}")
        return 0

    if db_url.startswith("postgresql://"):
        db_url = db_url.replace("postgresql://", "postgresql+psycopg://", 1)

    FAKE_URLS = {
        "https://v.douyin.com/xyz/",
        "https://v.douyin.com/abc123/",
        "my_video.mp4",
        "https://www.tiktok.com/@user/video/123",
    }

    try:
        engine = create_engine(db_url)
        with Session(engine) as session:
            from worker.application.render_strategies.dubbing_strategy import DubbingStrategy
            from worker.domain.render_contract import RenderContract, RenderMode, RenderStopStage

            strategy, processed_count = DubbingStrategy(), 0
            worker_id = os.getenv("VISIONFLOW_WORKER_ID") or f"pid-{os.getpid()}"
            # A worker claims one row at a time.  PostgreSQL SKIP LOCKED makes
            # concurrent invocations safe; expired leases are recovered.
            for _ in range(10):
                wf = claim_next_dubbing_workflow(session, worker_id=worker_id)
                if not wf:
                    break
                proj = session.get(VideoProject, wf.project_id)
                if not proj:
                    wf.state = "FAILED"
                    session.commit()
                    continue
                wf_id_str = str(wf.id)
                print(f"\n[ProcessQueuedJobs] === STARTING DUBBING RENDER FOR WORKFLOW #{wf_id_str} ===")
                manifest = wf.prompt_manifest or {}
                payload = wf.input_payload or {}
                dub_meta = {**payload, **manifest}
                job_dict = {
                    "id": wf_id_str,
                    "video_title_idea": proj.title,
                    "scenes_layout_json": json.dumps(dub_meta),
                }
                contract = RenderContract(
                    job_id=wf_id_str,
                    title=proj.title or "Video Lồng Tiếng AI",
                    topic=dub_meta.get("dub_source_url") or proj.title or "AI Dubbing",
                    audience="auto-dubbing",
                    mode=RenderMode.TRANSLATE_DUB,
                    stop_at=RenderStopStage.VIDEO,
                    voice_code=dub_meta.get("voice_code") or "edge-nam-minh",
                    metadata=dub_meta,
                )

                try:
                    output_path = asyncio.run(strategy.execute(job_dict, contract))
                    print(f"[ProcessQueuedJobs] ✅ Workflow #{wf_id_str} completed -> {output_path}")
                    processed_count += 1
                    # dubbing_bridge sẽ cập nhật state → APPROVAL_PENDING
                except Exception as run_err:
                    print(f"[ProcessQueuedJobs Error] ❌ Workflow #{wf_id_str} failed: {run_err}")
                    try:
                        wf.state = "FAILED"
                        session.commit()
                        print(f"[ProcessQueuedJobs] Marked Workflow #{wf_id_str} as FAILED in PostgreSQL.")
                    except Exception as commit_err:
                        session.rollback()
                        print(f"[ProcessQueuedJobs] Failed to update state for #{wf_id_str}: {commit_err}")

            return processed_count
    except Exception as exc:
        print(f"[ProcessQueuedJobs PostgreSQL Error] {exc}")
        return 0


def process_mysql_jobs() -> int:
    """Scanning legacy MySQL video_pipeline_jobs table (Fallback)."""
    try:
        from worker.infrastructure.database import get_db_connection
        from worker.application.render_use_case import handle_render
        conn = get_db_connection()
    except Exception as e:
        print(f"[ProcessQueuedJobs] MySQL Connection skipped/unavailable: {e}")
        return 0

    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, style_preset, video_title_idea
                FROM video_pipeline_jobs
                WHERE pipeline_state = 'QUEUED'
                ORDER BY id ASC
                LIMIT 10
                """
            )
            jobs = cursor.fetchall()
        conn.close()

        if not jobs:
            print("[ProcessQueuedJobs] No QUEUED jobs found in MySQL video_pipeline_jobs.")
            return 0

        print(f"[ProcessQueuedJobs] Found {len(jobs)} QUEUED job(s) in MySQL:")
        processed = 0
        for job in jobs:
            job_id = job["id"]
            print(f"\n[ProcessQueuedJobs] === STARTING MYSQL RENDER FOR JOB #{job_id} ===")
            try:
                asyncio.run(handle_render(job_id))
                print(f"[ProcessQueuedJobs] ✅ MySQL Job #{job_id} completed successfully.")
                processed += 1
            except Exception as err:
                print(f"[ProcessQueuedJobs Error] ❌ MySQL Job #{job_id} failed: {err}")
        return processed
    except Exception as exc:
        print(f"[ProcessQueuedJobs MySQL Error] {exc}")
        return 0


def process_all_queued_jobs() -> None:
    print("=== Scanning for Queued Render Jobs ===")
    pg_count = process_postgresql_jobs()
    my_count = process_mysql_jobs()
    print(f"=== Completed Queued Jobs Pass (PostgreSQL: {pg_count}, MySQL: {my_count}) ===")


if __name__ == "__main__":
    process_all_queued_jobs()
