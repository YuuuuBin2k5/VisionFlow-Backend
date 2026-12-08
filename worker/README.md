# Worker Architecture Guide

## Mục đích

`worker/` là runtime Python xử lý render/media pipeline và publisher path cho AgentBot. Worker nhận job từ backend/orchestrator, đọc dữ liệu job, render video, cập nhật tiến độ và đăng/publish khi được yêu cầu.

## FFprobe dependency

Media inspection requires an executable **FFmpeg ffprobe**, not an unrelated Python package with the same command name. The resolver checks `-version` with a bounded timeout before using a candidate.

Selection order: explicit `VISIONFLOW_FFPROBE_PATH`, optional workspace `.tools/ffmpeg/ffprobe.exe` (`ffprobe` on Linux), sibling of imageio-ffmpeg, then each PATH entry. An invalid explicit override fails with an actionable error; broken automatic candidates are skipped. The app never downloads binaries at runtime.

Install FFprobe from your OS package or a build linked by [FFmpeg downloads](https://ffmpeg.org/download.html). For local Windows tooling, extract the binary into the ignored workspace tools directory or set `VISIONFLOW_FFPROBE_PATH` for the worker process. Check the archive SHA-256 against its publisher's checksum before use. Do not commit binaries or modify machine-wide PATH as part of a code fix.

Verification from backend: `venv/Scripts/python.exe -m pytest tests/test_ffprobe_resolution.py tests/test_phase6_render_qc.py -q`. Unit resolver tests mock processes; Phase 6 checks actual rendered media and requires working tools.

Worker dùng mô hình **Modular Monolith + Pipeline Use Cases + Ports/Adapters nhẹ**. Không tách microservice trong giai đoạn này.

## Bản đồ module

```text
worker/
├── main.py              # CLI entrypoint: parse args and route PLANNING/RENDER/PUBLISH
├── domain/              # Pure rules: scheduling, metadata parsing, caption policy
├── application/         # Use-case orchestration slices
├── infrastructure/      # DB, browser/download, external integration adapters
├── services/            # Media, music, render, publisher concrete services
├── utils/               # Low-level helpers
└── config.py            # Env-based configuration
```

## Quy tắc viết code

- `main.py` chỉ điều phối command, không thêm business rule mới.
- Logic thuần, dễ test đặt trong `domain/`.
- Luồng render/publish/planning đặt trong `application/`.
- Code có side effect như DB, browser, filesystem, download đặt trong `infrastructure/`.
- Các implementation nặng đã có như media, music, publisher giữ trong `services/`.
- Telemetry lên cockpit phải đi qua `services/cockpit_bridge.py` hoặc adapter được chỉ định.

## Mẫu import chuẩn

```python
from worker.domain.scheduling import build_safe_campaign_schedule
from worker.infrastructure.database import get_db_connection, log_realtime_progress
from worker.application.publish_use_case import handle_publish
```

## Điều cấm kỵ

- Không tạo thêm `utils.py` tổng hợp cho mọi thứ.
- Không để domain import DB, HTTP, browser hoặc service nặng.
- Không để service import ngược application use case.
- Không hard-code secret/API key/path production.
- Không đổi behavior render/publish trong một lượt refactor chỉ nhằm tách file.
