"""Evaluate Phase 7 readiness from blind human review; never launches a canary."""
# ruff: noqa: E402
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from production.asset_benchmark import CanaryThresholds, evaluate_canary_readiness


def main() -> int:
    parser = argparse.ArgumentParser(description="VisionFlow Phase 7 asset canary readiness gate")
    parser.add_argument("review_csv", type=Path)
    parser.add_argument("metadata_json", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--minimum-reviewed-intents", type=int, default=20)
    args = parser.parse_args()
    report = evaluate_canary_readiness(
        args.review_csv,
        args.metadata_json,
        CanaryThresholds(minimum_reviewed_intents=args.minimum_reviewed_intents),
    )
    payload = report.model_dump(mode="json")
    rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered)
    return 0 if report.status == "READY" else 2


if __name__ == "__main__":
    raise SystemExit(main())
