from __future__ import annotations

import csv
import json

from production.asset_benchmark import CanaryThresholds, benchmark_id_for_metadata, evaluate_canary_readiness


FIELDS = [
    "benchmark_id", "intent_id", "candidate_id", "relevance_rating", "wrong_entity",
    "wrong_action", "wrong_era", "generic_visual", "near_duplicate", "rights_problem",
    "misleading_evidence",
]


def _packet(tmp_path, *, top1_flags=None, alternate_flags=None):
    mappings = [
        {"candidate_id": "legacy-1", "intent_id": "intent-1", "resolver": "legacy", "original_rank": 1},
        {"candidate_id": "v2-1", "intent_id": "intent-1", "resolver": "v2", "original_rank": 1},
    ]
    if alternate_flags is not None:
        mappings.append(
            {"candidate_id": "v2-2", "intent_id": "intent-1", "resolver": "v2", "original_rank": 2}
        )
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
            "relevance_rating": 3,
            **(top1_flags or {}),
        },
    ]
    if alternate_flags is not None:
        rows.append({
            "benchmark_id": metadata["benchmark_id"],
            "intent_id": "intent-1",
            "candidate_id": "v2-2",
            "relevance_rating": 1,
            **alternate_flags,
        })
    review_path = tmp_path / "review.csv"
    with review_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    return review_path, metadata_path


def _evaluate(paths):
    return evaluate_canary_readiness(*paths, CanaryThresholds(minimum_reviewed_intents=1))


def test_phase17_blocks_wrong_entity_on_selected_v2_candidate(tmp_path):
    result = _evaluate(_packet(tmp_path, top1_flags={"wrong_entity": True}))

    assert result.status == "NOT_READY"
    assert "TOP1_WRONG_ENTITY_RATE_EXCEEDED" in result.failed_gates
    assert result.metrics["v2"]["top1_wrong_entity_rate"] == 1.0


def test_phase17_blocks_wrong_action_on_selected_v2_candidate(tmp_path):
    result = _evaluate(_packet(tmp_path, top1_flags={"wrong_action": True}))

    assert result.status == "NOT_READY"
    assert "TOP1_WRONG_ACTION_RATE_EXCEEDED" in result.failed_gates
    assert result.metrics["v2"]["top1_wrong_action_rate"] == 1.0


def test_phase17_reports_but_does_not_hard_block_wrong_alternate(tmp_path):
    result = _evaluate(_packet(tmp_path, alternate_flags={"wrong_entity": True, "wrong_action": True}))

    assert result.status == "READY"
    assert result.failed_gates == []
    assert result.metrics["v2"]["wrong_entity_rate"] == 0.5
    assert result.metrics["v2"]["wrong_action_rate"] == 0.5
    assert result.metrics["v2"]["top1_wrong_entity_rate"] == 0.0
    assert result.metrics["v2"]["top1_wrong_action_rate"] == 0.0
    assert result.decision_contract_version == "asset-canary-readiness-v4"
