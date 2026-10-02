"""Import and report Asset Resolver human feedback without a UI."""
# ruff: noqa: E402
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from production.asset_feedback import AssetFeedbackService


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="VisionFlow asset feedback workflow")
    commands = root.add_subparsers(dest="command", required=True)
    for name in ("import-json", "import-csv"):
        command = commands.add_parser(name)
        command.add_argument("path", type=Path)
    benchmark = commands.add_parser("import-benchmark")
    benchmark.add_argument("review_csv", type=Path)
    benchmark.add_argument("metadata_json", type=Path)
    report = commands.add_parser("report")
    report.add_argument("--output", type=Path)
    recommend = commands.add_parser("recommend")
    recommend.add_argument("--minimum-labelled-samples", type=int, default=20)
    return root


def main() -> int:
    args = parser().parse_args()
    service = AssetFeedbackService()
    if args.command == "import-json":
        result = {"imported": len(service.import_json(args.path))}
    elif args.command == "import-csv":
        result = {"imported": len(service.import_csv(args.path))}
    elif args.command == "import-benchmark":
        result = {"imported": len(service.import_benchmark_review(args.review_csv, args.metadata_json))}
    elif args.command == "recommend":
        result = {
            "auto_applied": False,
            "recommendations": [
                item.model_dump(mode="json")
                for item in service.recommend_weights(args.minimum_labelled_samples)
            ],
        }
    else:
        result = service.report()
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
