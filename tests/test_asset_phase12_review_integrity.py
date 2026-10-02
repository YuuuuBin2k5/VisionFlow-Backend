from __future__ import annotations

import csv
import json

from production.asset_benchmark import CanaryThresholds, benchmark_id_for_metadata, evaluate_canary_readiness


FIELDS = [
    "benchmark_id", "intent_id", "candidate_id", "relevance_rating", "wrong_entity", "wrong_action",
    "wrong_era", "generic_visual", "near_duplicate", "rights_problem", "misleading_evidence",
]


def _write_packet(tmp_path, reviews, mappings):
    metadata = {
        "schema_version": "asset-benchmark-v1.6",
        "visual_embedding_mode": "ACTIVE",
        "phase2_decision_valid": True,
        "resolver_mapping": mappings,
        "errors": {},
    }
    metadata["benchmark_id"] = benchmark_id_for_metadata(metadata)
    review_path = tmp_path / "review.csv"
    with review_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows({"benchmark_id": metadata["benchmark_id"], **row} for row in reviews)
    metadata_path = tmp_path / "metadata.json"
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    return review_path, metadata_path


def _mapping(candidate_id, resolver, intent_id="intent-1"):
    return {
        "candidate_id": candidate_id,
        "intent_id": intent_id,
        "resolver": resolver,
        "original_rank": 1,
    }


def _review(candidate_id, rating=3, intent_id="intent-1", **flags):
    return {
        "intent_id": intent_id,
        "candidate_id": candidate_id,
        "relevance_rating": rating,
        **flags,
    }


def _evaluate(paths):
    return evaluate_canary_readiness(*paths, CanaryThresholds(minimum_reviewed_intents=1))


def test_phase12_blocks_duplicate_review_without_inflating_metrics(tmp_path):
    mappings = [_mapping("legacy-1", "legacy"), _mapping("v2-1", "v2")]
    reviews = [_review("legacy-1", 2), _review("v2-1"), _review("v2-1", 0)]

    result = _evaluate(_write_packet(tmp_path, reviews, mappings))

    assert result.status == "BLOCKED"
    assert "DUPLICATE_REVIEW_CANDIDATE_ID" in result.blockers
    assert result.review_rows == 3
    assert result.valid_review_rows == 2
    assert result.labelled_candidates == {"legacy": 1, "v2": 1}


def test_phase12_blocks_unknown_candidate_and_intent_mismatch(tmp_path):
    mappings = [_mapping("legacy-1", "legacy"), _mapping("v2-1", "v2")]
    reviews = [
        _review("legacy-1", 2, intent_id="wrong-intent"),
        _review("v2-1"),
        _review("unknown-1"),
    ]

    result = _evaluate(_write_packet(tmp_path, reviews, mappings))

    assert result.status == "BLOCKED"
    assert {"REVIEW_INTENT_MISMATCH", "UNKNOWN_REVIEW_CANDIDATE_ID", "INCOMPLETE_HUMAN_REVIEW"} <= set(result.blockers)


def test_phase12_blocks_invalid_rating_and_boolean(tmp_path):
    mappings = [_mapping("legacy-1", "legacy"), _mapping("v2-1", "v2")]
    reviews = [
        _review("legacy-1", "excellent"),
        _review("v2-1", misleading_evidence="maybe"),
    ]

    result = _evaluate(_write_packet(tmp_path, reviews, mappings))

    assert result.status == "BLOCKED"
    assert {"INVALID_RELEVANCE_RATING", "INVALID_REVIEW_BOOLEAN", "INCOMPLETE_HUMAN_REVIEW"} <= set(result.blockers)


def test_phase12_requires_every_exported_candidate_to_be_reviewed(tmp_path):
    mappings = [
        _mapping("legacy-1", "legacy"),
        _mapping("v2-1", "v2"),
        {**_mapping("v2-2", "v2"), "original_rank": 2},
    ]
    reviews = [_review("legacy-1", 2), _review("v2-1")]

    result = _evaluate(_write_packet(tmp_path, reviews, mappings))

    assert result.status == "BLOCKED"
    assert "INCOMPLETE_HUMAN_REVIEW" in result.blockers


def test_phase12_accepts_complete_strict_review(tmp_path):
    mappings = [_mapping("legacy-1", "legacy"), _mapping("v2-1", "v2")]
    reviews = [_review("legacy-1", 2), _review("v2-1")]

    result = _evaluate(_write_packet(tmp_path, reviews, mappings))

    assert result.status == "READY"
    assert result.blockers == []
    assert result.review_rows == result.valid_review_rows == 2
