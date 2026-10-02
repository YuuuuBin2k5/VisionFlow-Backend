from __future__ import annotations

import csv
import json

from production.asset_benchmark import (
    BenchmarkCandidate,
    BenchmarkIntentResult,
    BenchmarkReport,
    CanaryThresholds,
    benchmark_id_for_metadata,
    evaluate_canary_readiness,
    export_report,
)
from scripts.validate_asset_benchmark_packet import validate_metadata


def _report(provider_asset_id: str = "asset-1") -> BenchmarkReport:
    candidate = BenchmarkCandidate(
        rank=1,
        provider="pexels",
        provider_asset_id=provider_asset_id,
        source_url="https://example.test/review.mp4",
        final_score=0.75,
    )
    return BenchmarkReport(
        visual_embedding_mode="ACTIVE",
        phase2_decision_valid=True,
        results=[BenchmarkIntentResult(
            intent_id="intent-1",
            category="artifact",
            visual_intent={"description": "ancient artifact"},
            legacy_candidates=[candidate],
            v2_candidates=[candidate.model_copy(deep=True)],
            embedding_mode="ACTIVE",
        )],
    )


def _export(tmp_path, report: BenchmarkReport):
    tmp_path.mkdir(parents=True, exist_ok=True)
    json_path = tmp_path / "asset_benchmark.json"
    csv_path = tmp_path / "asset_benchmark.csv"
    export_report(report, json_path, csv_path)
    metadata_path = tmp_path / "asset_benchmark.metadata.json"
    return json_path, csv_path, metadata_path


def test_phase14_exports_one_id_across_blind_and_private_artifacts(tmp_path):
    json_path, csv_path, metadata_path = _export(tmp_path, _report())

    blind = json.loads(json_path.read_text(encoding="utf-8"))
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))

    assert blind["benchmark_id"] == metadata["benchmark_id"]
    assert {row["benchmark_id"] for row in rows} == {metadata["benchmark_id"]}
    assert metadata["benchmark_id"] == benchmark_id_for_metadata(metadata)
    assert all("resolver" not in row for row in rows)


def test_phase14_blocks_review_mixed_with_another_benchmark(tmp_path):
    _, review_csv, _ = _export(tmp_path / "run-a", _report("asset-a"))
    _, _, metadata_json = _export(tmp_path / "run-b", _report("asset-b"))

    result = evaluate_canary_readiness(
        review_csv,
        metadata_json,
        CanaryThresholds(minimum_reviewed_intents=1),
    )

    assert result.status == "BLOCKED"
    assert "REVIEW_BENCHMARK_ID_MISMATCH" in result.blockers


def test_phase14_detects_private_mapping_tampering(tmp_path):
    _, _, metadata_path = _export(tmp_path, _report())
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["resolver_mapping"][0]["scores"]["final_score"] = 0.01

    assert "BENCHMARK_ID_MISMATCH" in validate_metadata(metadata)
