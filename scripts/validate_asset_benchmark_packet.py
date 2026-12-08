"""Validate a generated benchmark packet before it reaches human reviewers."""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
import sys
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from production.asset_benchmark import benchmark_id_for_metadata


REVIEW_FLAGS = {
    "wrong_entity",
    "wrong_action",
    "wrong_era",
    "generic_visual",
    "near_duplicate",
    "rights_problem",
    "misleading_evidence",
}
BLIND_ROW_FIELDS = {
    "benchmark_id",
    "intent_id",
    "category",
    "visual_intent",
    "candidate_id",
    "review_url",
    "relevance_rating",
    *REVIEW_FLAGS,
}
BLIND_JSON_FIELDS = {
    "schema_version",
    "benchmark_id",
    "human_labels_present",
    "visual_embedding_mode",
    "phase2_decision_valid",
    "validity_note",
    "summary",
    "review_candidates",
}


def validate_metadata(metadata: dict[str, Any]) -> list[str]:
    blockers = []
    benchmark_id = str(metadata.get("benchmark_id") or "").strip()
    if not benchmark_id:
        blockers.append("BENCHMARK_ID_MISSING")
    elif benchmark_id != benchmark_id_for_metadata(metadata):
        blockers.append("BENCHMARK_ID_MISMATCH")
    if metadata.get("visual_embedding_mode") != "ACTIVE":
        blockers.append("VISUAL_EMBEDDING_NOT_ACTIVE")
    if metadata.get("phase2_decision_valid") is not True:
        blockers.append("PHASE2_DECISION_INVALID")
    if any(metadata.get("errors", {}).values()):
        blockers.append("PROVIDER_ERRORS_PRESENT")
    mapping = metadata.get("resolver_mapping") or []
    resolvers = {row.get("resolver") for row in mapping}
    if not mapping or resolvers != {"legacy", "v2"}:
        blockers.append("INCOMPLETE_RESOLVER_MAPPING")
    return blockers


def validate_bundle(
    metadata: dict[str, Any],
    blind_json: dict[str, Any],
    csv_rows: list[dict[str, str]],
    csv_fields: list[str] | None,
) -> list[str]:
    """Validate all exported files as one pre-review artifact bundle."""
    blockers = validate_metadata(metadata)
    if not isinstance(blind_json, dict):
        return list(dict.fromkeys([*blockers, "BLIND_JSON_SCHEMA_INVALID"]))
    if set(blind_json) != BLIND_JSON_FIELDS:
        blockers.append("BLIND_JSON_SCHEMA_INVALID")
    benchmark_id = str(metadata.get("benchmark_id") or "").strip()
    if str(blind_json.get("benchmark_id") or "").strip() != benchmark_id:
        blockers.append("BLIND_JSON_BENCHMARK_ID_MISMATCH")
    if blind_json.get("human_labels_present") is not False or blind_json.get("summary") is not None:
        blockers.append("BLIND_JSON_MUST_BE_UNLABELLED")

    json_rows = blind_json.get("review_candidates")
    if not isinstance(json_rows, list) or not json_rows:
        blockers.append("BLIND_JSON_CANDIDATES_MISSING")
        json_rows = []
    if set(csv_fields or []) != BLIND_ROW_FIELDS or len(csv_fields or []) != len(BLIND_ROW_FIELDS):
        blockers.append("BLIND_CSV_SCHEMA_INVALID")
    if not csv_rows:
        blockers.append("BLIND_CSV_CANDIDATES_MISSING")

    metadata_rows = metadata.get("resolver_mapping") or []
    metadata_ids = _unique_candidate_ids(metadata_rows, "METADATA_CANDIDATE_ID_INVALID", blockers)
    json_ids = _unique_candidate_ids(json_rows, "BLIND_JSON_CANDIDATE_ID_INVALID", blockers)
    csv_ids = _unique_candidate_ids(csv_rows, "BLIND_CSV_CANDIDATE_ID_INVALID", blockers)
    if json_ids != metadata_ids:
        blockers.append("BLIND_JSON_CANDIDATE_SET_MISMATCH")
    if csv_ids != metadata_ids:
        blockers.append("BLIND_CSV_CANDIDATE_SET_MISMATCH")

    json_by_id = {str(row.get("candidate_id")): row for row in json_rows if isinstance(row, dict)}
    for row in json_rows:
        if not isinstance(row, dict) or set(row) != BLIND_ROW_FIELDS:
            blockers.append("BLIND_JSON_SCHEMA_INVALID")
            continue
        if str(row.get("benchmark_id") or "").strip() != benchmark_id:
            blockers.append("BLIND_JSON_ROW_BENCHMARK_ID_MISMATCH")
        if not _row_is_unlabelled(row):
            blockers.append("BLIND_JSON_PRELABELLED")

    for row in csv_rows:
        if str(row.get("benchmark_id") or "").strip() != benchmark_id:
            blockers.append("BLIND_CSV_ROW_BENCHMARK_ID_MISMATCH")
        if not _row_is_unlabelled(row):
            blockers.append("BLIND_CSV_PRELABELLED")
        json_row = json_by_id.get(str(row.get("candidate_id")))
        if json_row is None:
            continue
        comparable = ("benchmark_id", "intent_id", "category", "candidate_id", "review_url")
        if any(str(row.get(name) or "") != str(json_row.get(name) or "") for name in comparable):
            blockers.append("BLIND_JSON_CSV_ROW_MISMATCH")
        try:
            csv_intent = json.loads(row.get("visual_intent") or "null")
        except json.JSONDecodeError:
            blockers.append("BLIND_CSV_VISUAL_INTENT_INVALID")
        else:
            if csv_intent != json_row.get("visual_intent"):
                blockers.append("BLIND_JSON_CSV_ROW_MISMATCH")
    return list(dict.fromkeys(blockers))


def _unique_candidate_ids(rows: Any, error: str, blockers: list[str]) -> set[str]:
    if not isinstance(rows, list):
        blockers.append(error)
        return set()
    values: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            blockers.append(error)
            continue
        candidate_id = str(row.get("candidate_id") or "").strip()
        if not candidate_id:
            blockers.append(error)
            continue
        values.append(candidate_id)
    if len(values) != len(set(values)):
        blockers.append(error)
    return set(values)


def _row_is_unlabelled(row: dict[str, Any]) -> bool:
    rating = row.get("relevance_rating")
    if rating not in (None, ""):
        return False
    false_values = (False, None, "", "0", "false", "False")
    return all(row.get(name) in false_values for name in REVIEW_FLAGS)


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate VisionFlow blind asset benchmark packet")
    parser.add_argument("metadata_json", type=Path)
    parser.add_argument("blind_json", type=Path)
    parser.add_argument("blind_csv", type=Path)
    args = parser.parse_args()
    metadata = json.loads(args.metadata_json.read_text(encoding="utf-8"))
    blind_json = json.loads(args.blind_json.read_text(encoding="utf-8"))
    with args.blind_csv.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        csv_rows = list(reader)
        csv_fields = reader.fieldnames
    blockers = validate_bundle(metadata, blind_json, csv_rows, csv_fields)
    print(json.dumps({
        "status": "VALID" if not blockers else "BLOCKED",
        "blockers": blockers,
        "human_review_started": False,
    }, ensure_ascii=False, indent=2))
    return 0 if not blockers else 2


if __name__ == "__main__":
    raise SystemExit(main())
