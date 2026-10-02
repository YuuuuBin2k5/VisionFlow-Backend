"""Phase 8 runtime preflight. It never downloads models or calls providers."""
# ruff: noqa: E402
from __future__ import annotations

import argparse
import importlib
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from production.asset_resolver import PexelsStockAdapter


MANDATORY_CHECKS = (
    "python_312_runtime",
    "open_clip_installed",
    "torch_installed",
    "pillow_installed",
    "pexels_key_configured",
    "pixabay_key_configured",
    "ffmpeg_available",
    "ffprobe_available",
)


def evaluate_preflight(checks: dict[str, bool]) -> dict[str, Any]:
    blockers = [name.upper() for name in MANDATORY_CHECKS if checks.get(name) is not True]
    return {
        "phase": "PHASE_8_REAL_EVIDENCE_ACQUISITION",
        "status": "READY_TO_BENCHMARK" if not blockers else "BLOCKED",
        "checks": {name: bool(checks.get(name)) for name in MANDATORY_CHECKS},
        "blockers": blockers,
        "benchmark_executed": False,
        "live_canary_executed": False,
        "publishing_attempted": False,
    }


def collect_checks() -> dict[str, bool]:
    return {
        "python_312_runtime": sys.version_info[:2] == (3, 12),
        "open_clip_installed": _module_importable("open_clip"),
        "torch_installed": _module_importable("torch"),
        "pillow_installed": _module_importable("PIL"),
        "pexels_key_configured": bool(PexelsStockAdapter().api_key),
        "pixabay_key_configured": bool(os.getenv("PIXABAY_API_KEY")),
        "ffmpeg_available": shutil.which("ffmpeg") is not None,
        "ffprobe_available": shutil.which("ffprobe") is not None,
    }


def _module_importable(name: str) -> bool:
    try:
        importlib.import_module(name)
        return True
    except Exception:
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="VisionFlow Phase 8 asset runtime preflight")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = evaluate_preflight(collect_checks())
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered)
    return 0 if report["status"] == "READY_TO_BENCHMARK" else 2


if __name__ == "__main__":
    raise SystemExit(main())
