from __future__ import annotations

import csv
import json

from production.asset_benchmark import CanaryThresholds, benchmark_id_for_metadata, evaluate_canary_readiness


FIELDS = [
    "benchmark_id", "intent_id", "candidate_id", "relevance_rating", "wrong_entity", "wrong_action",
    "wrong_era", "generic_visual", "near_duplicate", "rights_problem", "misleading_evidence",
]


def packet(tmp_path, *, mode="ACTIVE", valid=True, count=2, v2_rating=3, legacy_rating=2, v2_flags=None, errors=None):
    mappings, reviews = [], []
    for index in range(count):
        for resolver, rating in (("legacy", legacy_rating), ("v2", v2_rating)):
            candidate_id = f"candidate-{resolver}-{index}"
            mappings.append({
                "candidate_id": candidate_id, "intent_id": f"intent-{index}",
                "resolver": resolver, "provider": "pexels", "provider_asset_id": candidate_id,
                "original_rank": 1, "scores": {"selected": True},
            })
            reviews.append({
                "intent_id": f"intent-{index}", "candidate_id": candidate_id,
                "relevance_rating": rating,
                **(v2_flags or {} if resolver == "v2" else {}),
            })
    metadata = {
        "schema_version": "asset-benchmark-v1.6",
        "visual_embedding_mode": mode,
        "phase2_decision_valid": valid,
        "resolver_mapping": mappings,
        "errors": errors or {},
    }
    metadata["benchmark_id"] = benchmark_id_for_metadata(metadata)
    review_path = tmp_path / "review.csv"
    with review_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows({"benchmark_id": metadata["benchmark_id"], **row} for row in reviews)
    metadata_path = tmp_path / "review.metadata.json"
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    return review_path, metadata_path


def test_phase7_blocks_lexical_fallback_even_with_labels(tmp_path):
    paths = packet(tmp_path, mode="FALLBACK_LEXICAL")
    result = evaluate_canary_readiness(*paths, CanaryThresholds(minimum_reviewed_intents=2))
    assert result.status == "BLOCKED"
    assert "VISUAL_EMBEDDING_NOT_ACTIVE" in result.blockers
    assert result.live_canary_executed is False


def test_phase7_blocks_provider_errors_and_insufficient_review(tmp_path):
    paths = packet(tmp_path, count=1, errors={"intent-0": ["pexels:TimeoutError"]})
    result = evaluate_canary_readiness(*paths, CanaryThresholds(minimum_reviewed_intents=2))
    assert result.status == "BLOCKED"
    assert {"PROVIDER_ERRORS_PRESENT", "INSUFFICIENT_PAIRED_HUMAN_REVIEW"} <= set(result.blockers)


def test_phase7_not_ready_when_safety_gate_fails(tmp_path):
    paths = packet(tmp_path, v2_flags={"misleading_evidence": True})
    result = evaluate_canary_readiness(*paths, CanaryThresholds(minimum_reviewed_intents=2))
    assert result.status == "NOT_READY"
    assert result.failed_gates == ["MISLEADING_EVIDENCE_RATE_EXCEEDED"]


def test_phase7_ready_only_after_valid_paired_review(tmp_path):
    paths = packet(tmp_path)
    result = evaluate_canary_readiness(*paths, CanaryThresholds(minimum_reviewed_intents=2))
    assert result.status == "READY"
    assert result.reviewed_intents == 2
    assert result.labelled_candidates == {"legacy": 2, "v2": 2}
    assert result.metrics["v2"]["top1_mean_relevance"] == 3.0
    assert result.live_canary_executed is False
