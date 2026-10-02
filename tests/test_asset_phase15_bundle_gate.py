from __future__ import annotations

import csv
import json

from production.asset_benchmark import BenchmarkCandidate, BenchmarkIntentResult, BenchmarkReport, export_report
from scripts.validate_asset_benchmark_packet import validate_bundle


def _exported_bundle(tmp_path):
    candidate = BenchmarkCandidate(
        rank=1,
        provider="pexels",
        provider_asset_id="asset-1",
        source_url="https://example.test/asset-1.mp4",
        final_score=0.8,
    )
    report = BenchmarkReport(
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
    json_path = tmp_path / "asset_benchmark.json"
    csv_path = tmp_path / "asset_benchmark.csv"
    export_report(report, json_path, csv_path)
    metadata = json.loads((tmp_path / "asset_benchmark.metadata.json").read_text(encoding="utf-8"))
    blind_json = json.loads(json_path.read_text(encoding="utf-8"))
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        rows = list(reader)
        fields = list(reader.fieldnames or [])
    return metadata, blind_json, rows, fields


def test_phase15_accepts_complete_unlabelled_bundle(tmp_path):
    assert validate_bundle(*_exported_bundle(tmp_path)) == []


def test_phase15_blocks_missing_csv_candidate(tmp_path):
    metadata, blind_json, rows, fields = _exported_bundle(tmp_path)

    blockers = validate_bundle(metadata, blind_json, rows[:-1], fields)

    assert "BLIND_CSV_CANDIDATE_SET_MISMATCH" in blockers


def test_phase15_blocks_internal_field_leak_in_blind_json(tmp_path):
    metadata, blind_json, rows, fields = _exported_bundle(tmp_path)
    blind_json["review_candidates"][0]["resolver"] = "legacy"
    blind_json["resolver_mapping"] = metadata["resolver_mapping"]

    blockers = validate_bundle(metadata, blind_json, rows, fields)

    assert "BLIND_JSON_SCHEMA_INVALID" in blockers


def test_phase15_blocks_prelabelled_packet(tmp_path):
    metadata, blind_json, rows, fields = _exported_bundle(tmp_path)
    rows[0]["relevance_rating"] = "3"

    blockers = validate_bundle(metadata, blind_json, rows, fields)

    assert "BLIND_CSV_PRELABELLED" in blockers
