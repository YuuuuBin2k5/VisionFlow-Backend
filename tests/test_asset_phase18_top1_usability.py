from __future__ import annotations

import csv
import json

from production.asset_benchmark import CanaryThresholds, benchmark_id_for_metadata, evaluate_canary_readiness


FIELDS = [
    "benchmark_id", "intent_id", "candidate_id", "relevance_rating", "wrong_entity",
    "wrong_action", "wrong_era", "generic_visual", "near_duplicate", "rights_problem",
    "misleading_evidence",
]


def _packet(tmp_path, v2_ratings):
    mappings = []
    reviews = []
    for index, v2_rating in enumerate(v2_ratings):
        intent_id = f"intent-{index}"
        for resolver, rating in (("legacy", v2_rating), ("v2", v2_rating)):
            candidate_id = f"{resolver}-{index}"
            mappings.append({
                "candidate_id": candidate_id,
                "intent_id": intent_id,
                "resolver": resolver,
                "original_rank": 1,
            })
            reviews.append({
                "intent_id": intent_id,
                "candidate_id": candidate_id,
                "relevance_rating": rating,
            })
    metadata = {
        "schema_version": "asset-benchmark-v1.6",
        "visual_embedding_mode": "ACTIVE",
        "phase2_decision_valid": True,
        "resolver_mapping": mappings,
        "errors": {},
    }
    metadata["benchmark_id"] = benchmark_id_for_metadata(metadata)
    metadata_path = tmp_path / "metadata.json"
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")

    review_path = tmp_path / "review.csv"
    with review_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows({"benchmark_id": metadata["benchmark_id"], **row} for row in reviews)
    return review_path, metadata_path


def _evaluate(paths):
    return evaluate_canary_readiness(
        *paths,
        CanaryThresholds(minimum_reviewed_intents=10),
    )


def test_phase18_allows_exact_ninety_percent_top1_usability(tmp_path):
    result = _evaluate(_packet(tmp_path, [3] * 9 + [0]))

    assert result.status == "READY"
    assert result.metrics["v2"]["top1_usable_rate"] == 0.9


def test_phase18_blocks_tail_failure_hidden_by_high_average(tmp_path):
    result = _evaluate(_packet(tmp_path, [3] * 8 + [0, 0]))

    assert result.metrics["v2"]["top1_mean_relevance"] == 2.4
    assert result.metrics["v2"]["top1_usable_rate"] == 0.8
    assert result.status == "NOT_READY"
    assert "V2_TOP1_USABLE_RATE_BELOW_MINIMUM" in result.failed_gates


def test_phase18_rating_two_counts_as_usable_and_versions_receipt(tmp_path):
    result = _evaluate(_packet(tmp_path, [2] * 10))

    assert result.status == "READY"
    assert result.metrics["v2"]["top1_usable_rate"] == 1.0
    assert result.decision_contract_version == "asset-canary-readiness-v4"
