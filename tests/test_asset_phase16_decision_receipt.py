from __future__ import annotations

import csv
import json

from production.asset_benchmark import CanaryThresholds, benchmark_id_for_metadata, evaluate_canary_readiness


FIELDS = [
    "benchmark_id", "intent_id", "candidate_id", "relevance_rating", "wrong_entity",
    "wrong_action", "wrong_era", "generic_visual", "near_duplicate", "rights_problem",
    "misleading_evidence",
]


def _packet(tmp_path, *, v2_rating=3):
    tmp_path.mkdir(parents=True, exist_ok=True)
    mappings = [
        {"candidate_id": "legacy-1", "intent_id": "intent-1", "resolver": "legacy", "original_rank": 1},
        {"candidate_id": "v2-1", "intent_id": "intent-1", "resolver": "v2", "original_rank": 1},
    ]
    metadata = {
        "schema_version": "asset-benchmark-v1.6",
        "visual_embedding_mode": "ACTIVE",
        "phase2_decision_valid": True,
        "resolver_mapping": mappings,
        "errors": {},
    }
    metadata["benchmark_id"] = benchmark_id_for_metadata(metadata)
    metadata_path = tmp_path / "metadata.json"
    metadata_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")

    review_path = tmp_path / "review.csv"
    rows = [
        {
            "benchmark_id": metadata["benchmark_id"],
            "intent_id": "intent-1",
            "candidate_id": "legacy-1",
            "relevance_rating": 2,
        },
        {
            "benchmark_id": metadata["benchmark_id"],
            "intent_id": "intent-1",
            "candidate_id": "v2-1",
            "relevance_rating": v2_rating,
        },
    ]
    with review_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    return review_path, metadata_path


def test_phase16_receipt_is_stable_for_identical_inputs(tmp_path):
    paths = _packet(tmp_path)
    thresholds = CanaryThresholds(minimum_reviewed_intents=1)

    first = evaluate_canary_readiness(*paths, thresholds)
    second = evaluate_canary_readiness(*paths, thresholds)

    assert first.status == "READY"
    assert first.decision_id == second.decision_id
    assert first.review_file_sha256 == second.review_file_sha256
    assert first.metadata_file_sha256 == second.metadata_file_sha256
    assert first.benchmark_id.startswith("benchmark-")
    assert first.decision_id.startswith("decision-")
    assert first.live_canary_executed is False


def test_phase16_review_change_produces_new_receipt(tmp_path):
    first_paths = _packet(tmp_path / "first", v2_rating=3)
    second_paths = _packet(tmp_path / "second", v2_rating=1)
    thresholds = CanaryThresholds(minimum_reviewed_intents=1)

    first = evaluate_canary_readiness(*first_paths, thresholds)
    second = evaluate_canary_readiness(*second_paths, thresholds)

    assert first.benchmark_id == second.benchmark_id
    assert first.review_file_sha256 != second.review_file_sha256
    assert first.decision_id != second.decision_id


def test_phase16_threshold_change_produces_new_decision_id(tmp_path):
    paths = _packet(tmp_path)

    strict = evaluate_canary_readiness(
        *paths,
        CanaryThresholds(minimum_reviewed_intents=1, top1_relevance_tolerance=0.0),
    )
    tolerant = evaluate_canary_readiness(
        *paths,
        CanaryThresholds(minimum_reviewed_intents=1, top1_relevance_tolerance=0.5),
    )

    assert strict.review_file_sha256 == tolerant.review_file_sha256
    assert strict.metadata_file_sha256 == tolerant.metadata_file_sha256
    assert strict.decision_id != tolerant.decision_id
