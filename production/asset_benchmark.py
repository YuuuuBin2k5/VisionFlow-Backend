"""Schema and utilities for human-reviewed Asset Resolver benchmarks."""
from __future__ import annotations

import csv
import hashlib
import io
import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field


class HumanReview(BaseModel):
    relevance_rating: int | None = Field(default=None, ge=0, le=3)
    wrong_entity: bool = False
    wrong_action: bool = False
    wrong_era: bool = False
    generic_visual: bool = False
    near_duplicate: bool = False
    rights_problem: bool = False
    misleading_evidence: bool = False


class BenchmarkCandidate(BaseModel):
    rank: int
    provider: str | None = None
    provider_asset_id: str | None = None
    source_url: str | None = None
    lexical_score: float = 0.0
    visual_similarity: float = 0.0
    quality_score: float = 0.0
    final_score: float = 0.0
    duplicate_penalty: float = 0.0
    selected: bool = False
    review: HumanReview = Field(default_factory=HumanReview)


class BenchmarkIntentResult(BaseModel):
    intent_id: str
    category: str
    visual_intent: dict[str, Any]
    legacy_candidates: list[BenchmarkCandidate] = Field(default_factory=list)
    v2_candidates: list[BenchmarkCandidate] = Field(default_factory=list)
    embedding_mode: Literal["ACTIVE", "FALLBACK_LEXICAL"]
    embedding_fallback_reason: str | None = None
    errors: list[str] = Field(default_factory=list)
    performance_diagnostics: dict[str, float | int] = Field(default_factory=dict)


class BenchmarkReport(BaseModel):
    schema_version: str = "asset-benchmark-v1.6"
    human_labels_present: bool = False
    visual_embedding_mode: Literal["ACTIVE", "FALLBACK_LEXICAL"] = "FALLBACK_LEXICAL"
    phase2_decision_valid: bool = False
    validity_note: str = "Actual-frame semantic ranking is not evaluated unless visual_embedding_mode is ACTIVE."
    results: list[BenchmarkIntentResult] = Field(default_factory=list)
    summary: dict[str, float | int] | None = None


class CanaryThresholds(BaseModel):
    """Conservative offline gates for a controlled production canary."""

    minimum_reviewed_intents: int = Field(default=20, ge=1)
    top1_relevance_tolerance: float = Field(default=0.10, ge=0.0, le=1.0)
    top3_usable_tolerance: float = Field(default=0.0, ge=0.0, le=1.0)
    minimum_top1_usable_rate: float = Field(default=0.90, ge=0.0, le=1.0)
    max_rights_problem_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    max_misleading_evidence_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    max_top1_wrong_entity_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    max_top1_wrong_action_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    max_wrong_era_rate: float = Field(default=0.10, ge=0.0, le=1.0)
    max_generic_visual_rate: float = Field(default=0.35, ge=0.0, le=1.0)
    max_near_duplicate_rate: float = Field(default=0.25, ge=0.0, le=1.0)


class CanaryReadinessReport(BaseModel):
    status: Literal["READY", "NOT_READY", "BLOCKED"]
    phase: str = "PHASE_7_CONTROLLED_CANARY"
    decision_contract_version: str = "asset-canary-readiness-v4"
    benchmark_id: str = ""
    review_file_sha256: str = ""
    metadata_file_sha256: str = ""
    decision_id: str = ""
    blockers: list[str] = Field(default_factory=list)
    failed_gates: list[str] = Field(default_factory=list)
    reviewed_intents: int = 0
    review_rows: int = 0
    valid_review_rows: int = 0
    labelled_candidates: dict[str, int] = Field(default_factory=dict)
    metrics: dict[str, dict[str, float | int | None]] = Field(default_factory=dict)
    thresholds: CanaryThresholds = Field(default_factory=CanaryThresholds)
    live_canary_executed: bool = False


def summarize_human_labels(report: BenchmarkReport, candidate_set: Literal["legacy", "v2"]) -> dict[str, float | int] | None:
    groups = [getattr(result, f"{candidate_set}_candidates") for result in report.results]
    top1 = [items[0] for items in groups if items and items[0].review.relevance_rating is not None]
    labelled = [item for items in groups for item in items if item.review.relevance_rating is not None]
    if not labelled:
        return None
    usable_groups = [items for items in groups if any(item.review.relevance_rating is not None for item in items[:3])]
    return {
        "labelled_candidates": len(labelled),
        "top1_mean_relevance": round(sum(item.review.relevance_rating or 0 for item in top1) / max(1, len(top1)), 3),
        "top3_usable_rate": round(sum(any((item.review.relevance_rating or 0) >= 2 for item in items[:3]) for items in usable_groups) / max(1, len(usable_groups)), 3),
        "wrong_entity_rate": _flag_rate(labelled, "wrong_entity"),
        "wrong_action_rate": _flag_rate(labelled, "wrong_action"),
        "wrong_era_rate": _flag_rate(labelled, "wrong_era"),
        "generic_footage_rate": _flag_rate(labelled, "generic_visual"),
        "duplicate_rate": _flag_rate(labelled, "near_duplicate"),
        "misleading_evidence_rate": _flag_rate(labelled, "misleading_evidence"),
    }


def evaluate_canary_readiness(
    review_csv: Path,
    metadata_json: Path,
    thresholds: CanaryThresholds | None = None,
) -> CanaryReadinessReport:
    """Evaluate blind human review without executing or approving a live canary."""
    thresholds = thresholds or CanaryThresholds()
    review_payload = review_csv.read_bytes()
    metadata_payload = metadata_json.read_bytes()
    review_file_sha256 = hashlib.sha256(review_payload).hexdigest()
    metadata_file_sha256 = hashlib.sha256(metadata_payload).hexdigest()
    metadata = json.loads(metadata_payload.decode("utf-8-sig"))
    mapping: dict[str, dict[str, Any]] = {}
    blockers: list[str] = []
    benchmark_id = str(metadata.get("benchmark_id") or "").strip()
    if not benchmark_id:
        blockers.append("BENCHMARK_ID_MISSING")
    elif benchmark_id != benchmark_id_for_metadata(metadata):
        blockers.append("BENCHMARK_ID_MISMATCH")
    if metadata.get("visual_embedding_mode") != "ACTIVE":
        blockers.append("VISUAL_EMBEDDING_NOT_ACTIVE")
    if metadata.get("phase2_decision_valid") is not True:
        blockers.append("PHASE2_DECISION_INVALID")
    for row in metadata.get("resolver_mapping", []):
        candidate_id = str(row.get("candidate_id") or "").strip()
        if not candidate_id:
            blockers.append("INVALID_RESOLVER_MAPPING")
            continue
        if candidate_id in mapping:
            blockers.append("DUPLICATE_METADATA_CANDIDATE_ID")
            continue
        mapping[candidate_id] = row
    if not mapping:
        blockers.append("RESOLVER_MAPPING_MISSING")
    if any(metadata.get("errors", {}).values()):
        blockers.append("PROVIDER_ERRORS_PRESENT")

    labelled: dict[str, list[tuple[dict[str, Any], HumanReview]]] = {"legacy": [], "v2": []}
    review_rows = 0
    seen_candidate_ids: set[str] = set()
    with io.StringIO(review_payload.decode("utf-8-sig"), newline="") as handle:
        reader = csv.DictReader(handle)
        columns = set(reader.fieldnames or [])
        required_columns = {"benchmark_id", "intent_id", "candidate_id", "relevance_rating", *HumanReview.model_fields}
        if not required_columns.issubset(columns):
            blockers.append("REVIEW_COLUMNS_MISSING")
        for row in reader:
            review_rows += 1
            if "benchmark_id" in columns and str(row.get("benchmark_id") or "").strip() != benchmark_id:
                blockers.append("REVIEW_BENCHMARK_ID_MISMATCH")
                continue
            candidate_id = str(row.get("candidate_id") or "").strip()
            if candidate_id in seen_candidate_ids:
                blockers.append("DUPLICATE_REVIEW_CANDIDATE_ID")
                continue
            seen_candidate_ids.add(candidate_id)
            actual = mapping.get(candidate_id)
            if actual is None:
                blockers.append("UNKNOWN_REVIEW_CANDIDATE_ID")
                continue
            if str(row.get("intent_id") or "").strip() != str(actual.get("intent_id") or "").strip():
                blockers.append("REVIEW_INTENT_MISMATCH")
                continue
            rating_value = row.get("relevance_rating")
            rating = _optional_rating(rating_value)
            if rating is None:
                if str(rating_value or "").strip():
                    blockers.append("INVALID_RELEVANCE_RATING")
                continue
            parsed_flags: dict[str, bool] = {}
            invalid_flag = False
            for name in HumanReview.model_fields:
                if name == "relevance_rating":
                    continue
                parsed = _optional_csv_bool(row.get(name))
                if parsed is None:
                    blockers.append("INVALID_REVIEW_BOOLEAN")
                    invalid_flag = True
                    break
                parsed_flags[name] = parsed
            if invalid_flag:
                continue
            if actual.get("resolver") not in labelled:
                blockers.append("INVALID_RESOLVER_MAPPING")
                continue
            review = HumanReview(
                relevance_rating=rating,
                **parsed_flags,
            )
            labelled[str(actual["resolver"])].append((actual, review))

    expected_candidate_ids = set(mapping)
    valid_candidate_ids = {
        str(actual["candidate_id"])
        for rows in labelled.values()
        for actual, _ in rows
    }
    if valid_candidate_ids != expected_candidate_ids:
        blockers.append("INCOMPLETE_HUMAN_REVIEW")

    intent_sets = {
        resolver: {
            str(actual.get("intent_id"))
            for actual, _ in rows
            if int(actual.get("original_rank") or 0) == 1
        }
        for resolver, rows in labelled.items()
    }
    reviewed_intents = len(intent_sets["legacy"] & intent_sets["v2"])
    if reviewed_intents < thresholds.minimum_reviewed_intents:
        blockers.append("INSUFFICIENT_PAIRED_HUMAN_REVIEW")
    if not labelled["legacy"] or not labelled["v2"]:
        blockers.append("HUMAN_LABELS_MISSING")

    metrics = {
        resolver: _readiness_metrics(rows)
        for resolver, rows in labelled.items()
    }
    failed: list[str] = []
    if not blockers:
        legacy, v2 = metrics["legacy"], metrics["v2"]
        if float(v2["top1_mean_relevance"] or 0.0) + thresholds.top1_relevance_tolerance < float(legacy["top1_mean_relevance"] or 0.0):
            failed.append("V2_TOP1_RELEVANCE_REGRESSION")
        if float(v2["top3_usable_rate"] or 0.0) + thresholds.top3_usable_tolerance < float(legacy["top3_usable_rate"] or 0.0):
            failed.append("V2_TOP3_USABLE_RATE_REGRESSION")
        if float(v2["top1_usable_rate"] or 0.0) < thresholds.minimum_top1_usable_rate:
            failed.append("V2_TOP1_USABLE_RATE_BELOW_MINIMUM")
        safety_gates = (
            ("rights_problem_rate", thresholds.max_rights_problem_rate, "RIGHTS_PROBLEM_RATE_EXCEEDED"),
            ("misleading_evidence_rate", thresholds.max_misleading_evidence_rate, "MISLEADING_EVIDENCE_RATE_EXCEEDED"),
            ("top1_wrong_entity_rate", thresholds.max_top1_wrong_entity_rate, "TOP1_WRONG_ENTITY_RATE_EXCEEDED"),
            ("top1_wrong_action_rate", thresholds.max_top1_wrong_action_rate, "TOP1_WRONG_ACTION_RATE_EXCEEDED"),
            ("wrong_era_rate", thresholds.max_wrong_era_rate, "WRONG_ERA_RATE_EXCEEDED"),
            ("generic_visual_rate", thresholds.max_generic_visual_rate, "GENERIC_VISUAL_RATE_EXCEEDED"),
            ("near_duplicate_rate", thresholds.max_near_duplicate_rate, "NEAR_DUPLICATE_RATE_EXCEEDED"),
        )
        for metric, maximum, code in safety_gates:
            if float(v2[metric] or 0.0) > maximum:
                failed.append(code)

    decision_contract_version = "asset-canary-readiness-v4"
    decision_id = _readiness_decision_id(
        contract_version=decision_contract_version,
        benchmark_id=benchmark_id,
        review_file_sha256=review_file_sha256,
        metadata_file_sha256=metadata_file_sha256,
        thresholds=thresholds,
    )
    return CanaryReadinessReport(
        status="BLOCKED" if blockers else ("NOT_READY" if failed else "READY"),
        decision_contract_version=decision_contract_version,
        benchmark_id=benchmark_id,
        review_file_sha256=review_file_sha256,
        metadata_file_sha256=metadata_file_sha256,
        decision_id=decision_id,
        blockers=list(dict.fromkeys(blockers)),
        failed_gates=failed,
        reviewed_intents=reviewed_intents,
        review_rows=review_rows,
        valid_review_rows=sum(len(rows) for rows in labelled.values()),
        labelled_candidates={key: len(value) for key, value in labelled.items()},
        metrics=metrics,
        thresholds=thresholds,
        live_canary_executed=False,
    )


def export_report(report: BenchmarkReport, json_path: Path, csv_path: Path) -> None:
    """Export a blind reviewer packet and a separate resolver mapping sidecar."""
    blind_rows: list[dict[str, Any]] = []
    mapping_rows: list[dict[str, Any]] = []
    for result in report.results:
        candidates = []
        for resolver_name, items in (("legacy", result.legacy_candidates), ("v2", result.v2_candidates)):
            for item in items:
                anonymous_id = _anonymous_candidate_id(result.intent_id, resolver_name, item)
                candidates.append((anonymous_id, item))
                mapping_rows.append({
                    "candidate_id": anonymous_id,
                    "intent_id": result.intent_id,
                    "resolver": resolver_name,
                    "provider": item.provider,
                    "provider_asset_id": item.provider_asset_id,
                    "source_url": item.source_url,
                    "original_rank": item.rank,
                    "scores": item.model_dump(exclude={"review", "provider", "provider_asset_id", "source_url", "rank"}),
                })
        for anonymous_id, item in sorted(candidates, key=lambda pair: pair[0]):
            blind_rows.append({
                "intent_id": result.intent_id,
                "category": result.category,
                "visual_intent": result.visual_intent,
                "candidate_id": anonymous_id,
                "review_url": item.source_url,
                **item.review.model_dump(),
                })
    benchmark_metadata = {
        "schema_version": report.schema_version,
        "visual_embedding_mode": report.visual_embedding_mode,
        "phase2_decision_valid": report.phase2_decision_valid,
        "resolver_mapping": mapping_rows,
    }
    benchmark_id = benchmark_id_for_metadata(benchmark_metadata)
    for row in blind_rows:
        row["benchmark_id"] = benchmark_id
    json_payload = {
        "schema_version": report.schema_version,
        "benchmark_id": benchmark_id,
        "human_labels_present": report.human_labels_present,
        "visual_embedding_mode": report.visual_embedding_mode,
        "phase2_decision_valid": report.phase2_decision_valid,
        "validity_note": report.validity_note,
        "summary": report.summary if report.human_labels_present else None,
        "review_candidates": blind_rows,
    }
    json_path.write_text(json.dumps(json_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    fieldnames = [
        "benchmark_id", "intent_id", "category", "visual_intent", "candidate_id", "review_url", "relevance_rating",
        "wrong_entity", "wrong_action", "wrong_era", "generic_visual",
        "near_duplicate", "rights_problem", "misleading_evidence",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in blind_rows:
            writer.writerow({**row, "visual_intent": json.dumps(row["visual_intent"], ensure_ascii=False)})
    metadata_path = json_path.with_name(f"{json_path.stem}.metadata.json")
    metadata_path.write_text(json.dumps({
        "schema_version": report.schema_version,
        "benchmark_id": benchmark_id,
        "visual_embedding_mode": report.visual_embedding_mode,
        "phase2_decision_valid": report.phase2_decision_valid,
        "validity_note": report.validity_note,
        "resolver_mapping": mapping_rows,
        "performance_diagnostics": {
            result.intent_id: result.performance_diagnostics for result in report.results
        },
        "errors": {result.intent_id: result.errors for result in report.results if result.errors},
    }, ensure_ascii=False, indent=2), encoding="utf-8")


def benchmark_id_for_metadata(metadata: dict[str, Any]) -> str:
    """Create a stable packet fingerprint without exposing private mapping data."""
    mapping = sorted(
        (
            {
                "candidate_id": row.get("candidate_id"),
                "intent_id": row.get("intent_id"),
                "resolver": row.get("resolver"),
                "provider": row.get("provider"),
                "provider_asset_id": row.get("provider_asset_id"),
                "original_rank": row.get("original_rank"),
                "scores": row.get("scores") or {},
            }
            for row in metadata.get("resolver_mapping", [])
        ),
        key=lambda row: (
            str(row["candidate_id"] or ""),
            str(row["resolver"] or ""),
            str(row["original_rank"] or ""),
        ),
    )
    identity = {
        "schema_version": metadata.get("schema_version"),
        "visual_embedding_mode": metadata.get("visual_embedding_mode"),
        "phase2_decision_valid": metadata.get("phase2_decision_valid"),
        "resolver_mapping": mapping,
    }
    canonical = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"benchmark-{hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:20]}"


def _readiness_decision_id(
    *,
    contract_version: str,
    benchmark_id: str,
    review_file_sha256: str,
    metadata_file_sha256: str,
    thresholds: CanaryThresholds,
) -> str:
    identity = {
        "contract_version": contract_version,
        "benchmark_id": benchmark_id,
        "review_file_sha256": review_file_sha256,
        "metadata_file_sha256": metadata_file_sha256,
        "thresholds": thresholds.model_dump(mode="json"),
    }
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    return f"decision-{hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:20]}"


def _anonymous_candidate_id(intent_id: str, resolver: str, item: BenchmarkCandidate) -> str:
    identity = "|".join([
        intent_id, resolver, str(item.provider or ""), str(item.provider_asset_id or ""), str(item.rank),
    ])
    return f"candidate-{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:12]}"


def _flag_rate(items: list[BenchmarkCandidate], name: str) -> float:
    return round(sum(bool(getattr(item.review, name)) for item in items) / max(1, len(items)), 3)


def _optional_rating(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        rating = int(value)
    except (TypeError, ValueError):
        return None
    return rating if 0 <= rating <= 3 else None


def _optional_csv_bool(value: Any) -> bool | None:
    if value is True or str(value).strip().lower() in {"1", "true", "yes", "y"}:
        return True
    if value is False or value in (None, "") or str(value).strip().lower() in {"0", "false", "no", "n"}:
        return False
    return None


def _readiness_metrics(rows: list[tuple[dict[str, Any], HumanReview]]) -> dict[str, float | int | None]:
    top1 = [review for actual, review in rows if int(actual.get("original_rank") or 0) == 1]
    by_intent: dict[str, list[HumanReview]] = {}
    for actual, review in rows:
        if int(actual.get("original_rank") or 999) <= 3:
            by_intent.setdefault(str(actual.get("intent_id")), []).append(review)
    count = len(rows)

    def flag_rate(name: str) -> float | None:
        return round(sum(bool(getattr(review, name)) for _, review in rows) / count, 4) if count else None

    def top1_flag_rate(name: str) -> float | None:
        return round(sum(bool(getattr(review, name)) for review in top1) / len(top1), 4) if top1 else None

    return {
        "labelled_candidates": count,
        "top1_mean_relevance": round(sum(review.relevance_rating or 0 for review in top1) / len(top1), 3) if top1 else None,
        "top1_usable_rate": round(sum((review.relevance_rating or 0) >= 2 for review in top1) / len(top1), 4) if top1 else None,
        "top3_usable_rate": round(sum(any((review.relevance_rating or 0) >= 2 for review in reviews) for reviews in by_intent.values()) / len(by_intent), 4) if by_intent else None,
        "rights_problem_rate": flag_rate("rights_problem"),
        "misleading_evidence_rate": flag_rate("misleading_evidence"),
        "wrong_entity_rate": flag_rate("wrong_entity"),
        "wrong_action_rate": flag_rate("wrong_action"),
        "top1_wrong_entity_rate": top1_flag_rate("wrong_entity"),
        "top1_wrong_action_rate": top1_flag_rate("wrong_action"),
        "wrong_era_rate": flag_rate("wrong_era"),
        "generic_visual_rate": flag_rate("generic_visual"),
        "near_duplicate_rate": flag_rate("near_duplicate"),
    }
