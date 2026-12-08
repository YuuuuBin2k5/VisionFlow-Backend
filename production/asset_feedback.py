"""Append-only human feedback learning for Asset Resolver decisions.

Human/editor labels remain the primary signal. Secondary delivery analytics are
stored for correlation only and can never change an asset quality label.
"""
from __future__ import annotations

import csv
import json
import os
import threading
import uuid
from abc import ABC, abstractmethod
from collections import defaultdict
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Literal

from pydantic import BaseModel, Field, model_validator
from production.tenant_scope import scoped_path


DEFAULT_FEEDBACK_PATH = Path(__file__).resolve().parent / ".asset_feedback_storage" / "feedback.jsonl"
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / ".asset_feedback_storage" / "ranking_configs.jsonl"


class AssetDecisionAction(str, Enum):
    SELECTED = "selected"
    REJECTED = "rejected"
    REPLACED = "replaced"


class AssetFeedbackFlags(BaseModel):
    wrong_entity: bool = False
    wrong_action: bool = False
    wrong_era: bool = False
    generic_visual: bool = False
    near_duplicate: bool = False
    misleading_evidence: bool = False
    rights_problem: bool = False


class AssetDecisionSnapshot(BaseModel):
    lexical_score: float = 0.0
    embedding_score: float = 0.0
    entity_score: float = 0.0
    action_score: float = 0.0
    era_score: float = 0.0
    quality_score: float = 0.0
    authority_score: float = 0.0
    vlm_score: float = 0.0
    duplicate_penalty: float = 0.0
    diversity_penalty: float = 0.0
    final_score: float = 0.0
    ranking_config_version: str = Field(min_length=1)
    embedding_model_id: str | None = None
    embedding_model_revision: str | None = None
    preprocessing_version: str | None = None
    vlm_model_id: str | None = None


class AssetFeedbackRecord(BaseModel):
    event_id: str = Field(default_factory=lambda: f"afe_{uuid.uuid4().hex}")
    feedback_id: str = Field(default_factory=lambda: f"afb_{uuid.uuid4().hex}")
    revision: int = Field(default=1, ge=1)
    previous_event_id: str | None = None
    visual_intent_id: str
    asset_candidate_id: str
    video_id: str
    scene_id: str
    action: AssetDecisionAction
    human_rating: int | None = Field(default=None, ge=0, le=3)
    flags: AssetFeedbackFlags = Field(default_factory=AssetFeedbackFlags)
    reviewer_notes: str | None = None
    reviewer_id: str | None = None
    provider: str = "unknown"
    visual_role: str = "unknown"
    content_bucket: str = "unknown"
    evidence_status: str = "unknown"
    story_position: str = "unknown"
    candidate_type: str = "unknown"
    snapshot: AssetDecisionSnapshot
    secondary_analytics: dict[str, float | int | str | None] = Field(default_factory=dict)
    source: Literal["resolver", "json_import", "csv_import", "benchmark_import", "analytics_revision"] = "resolver"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class RankingConfigVersion(BaseModel):
    version_id: str = Field(default_factory=lambda: f"rankcfg_{uuid.uuid4().hex[:12]}")
    parent_version_id: str | None = None
    weights: dict[str, float]
    status: Literal["ACTIVE", "PROPOSED", "ARCHIVED"] = "PROPOSED"
    reason: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class WeightRecommendation(BaseModel):
    parameter: str
    direction: Literal["increase", "decrease"]
    reason: str
    evidence_rate: float = Field(ge=0.0, le=1.0)
    labelled_samples: int = Field(ge=0)
    auto_applied: bool = False

    @model_validator(mode="after")
    def forbid_auto_apply(self):
        if self.auto_applied:
            raise ValueError("Asset feedback recommendations cannot auto-apply")
        return self


class AssetFeedbackRepository(ABC):
    @abstractmethod
    def append(self, record: AssetFeedbackRecord) -> AssetFeedbackRecord: ...

    @abstractmethod
    def list_events(self) -> list[AssetFeedbackRecord]: ...

    def latest_records(self) -> list[AssetFeedbackRecord]:
        latest: dict[str, AssetFeedbackRecord] = {}
        for record in self.list_events():
            current = latest.get(record.feedback_id)
            if current is None or record.revision > current.revision:
                latest[record.feedback_id] = record
        return list(latest.values())


class InMemoryAssetFeedbackRepository(AssetFeedbackRepository):
    def __init__(self, records: Iterable[AssetFeedbackRecord] | None = None):
        self._events = list(records or [])

    def append(self, record: AssetFeedbackRecord) -> AssetFeedbackRecord:
        self._events.append(record.model_copy(deep=True))
        return record

    def list_events(self) -> list[AssetFeedbackRecord]:
        return [record.model_copy(deep=True) for record in self._events]


class JsonlAssetFeedbackRepository(AssetFeedbackRepository):
    def __init__(self, path: Path | None = None):
        configured = os.getenv("VISIONFLOW_ASSET_FEEDBACK_PATH")
        self._base_path = path or (Path(configured) if configured else DEFAULT_FEEDBACK_PATH)
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        return scoped_path(self._base_path)

    def append(self, record: AssetFeedbackRecord) -> AssetFeedbackRecord:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(record.model_dump_json() + "\n")
        return record

    def list_events(self) -> list[AssetFeedbackRecord]:
        with self._lock:
            if not self.path.exists():
                return []
            records = []
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    records.append(AssetFeedbackRecord.model_validate_json(line))
            return records


class RankingConfigStore:
    def __init__(self, path: Path | None = None):
        configured = os.getenv("VISIONFLOW_RANKING_CONFIG_PATH")
        self._base_path = path or (Path(configured) if configured else DEFAULT_CONFIG_PATH)
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        return scoped_path(self._base_path)

    def append(self, config: RankingConfigVersion) -> RankingConfigVersion:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(config.model_dump_json() + "\n")
        return config

    def list_versions(self) -> list[RankingConfigVersion]:
        if not self.path.exists():
            return []
        return [RankingConfigVersion.model_validate_json(line) for line in self.path.read_text(encoding="utf-8").splitlines() if line.strip()]


class AssetFeedbackService:
    def __init__(
        self,
        repository: AssetFeedbackRepository | None = None,
        config_store: RankingConfigStore | None = None,
    ):
        self.repository = repository or JsonlAssetFeedbackRepository()
        self.config_store = config_store or RankingConfigStore()

    def record(self, record: AssetFeedbackRecord) -> AssetFeedbackRecord:
        return self.repository.append(record)

    def revise(
        self,
        feedback_id: str,
        *,
        human_rating: int | None = None,
        flags: AssetFeedbackFlags | None = None,
        reviewer_notes: str | None = None,
        reviewer_id: str | None = None,
    ) -> AssetFeedbackRecord:
        previous = next((item for item in self.repository.latest_records() if item.feedback_id == feedback_id), None)
        if previous is None:
            raise ValueError("ASSET_FEEDBACK_NOT_FOUND")
        revised = previous.model_copy(deep=True)
        revised.event_id = f"afe_{uuid.uuid4().hex}"
        revised.previous_event_id = previous.event_id
        revised.revision = previous.revision + 1
        revised.created_at = datetime.now(timezone.utc)
        if human_rating is not None:
            revised.human_rating = human_rating
        if flags is not None:
            revised.flags = flags
        if reviewer_notes is not None:
            revised.reviewer_notes = reviewer_notes
        if reviewer_id is not None:
            revised.reviewer_id = reviewer_id
        return self.repository.append(revised)

    def attach_secondary_analytics(
        self,
        feedback_id: str,
        analytics: dict[str, float | int | str | None],
    ) -> AssetFeedbackRecord:
        prohibited = {"human_rating", *AssetFeedbackFlags.model_fields.keys()}
        if prohibited & set(analytics):
            raise ValueError("ANALYTICS_CANNOT_SET_ASSET_QUALITY_LABELS")
        previous = next((item for item in self.repository.latest_records() if item.feedback_id == feedback_id), None)
        if previous is None:
            raise ValueError("ASSET_FEEDBACK_NOT_FOUND")
        revised = previous.model_copy(deep=True)
        revised.event_id = f"afe_{uuid.uuid4().hex}"
        revised.previous_event_id = previous.event_id
        revised.revision = previous.revision + 1
        revised.secondary_analytics = {**previous.secondary_analytics, **analytics}
        revised.source = "analytics_revision"
        revised.created_at = datetime.now(timezone.utc)
        return self.repository.append(revised)

    def import_json(self, path: Path) -> list[AssetFeedbackRecord]:
        payload = json.loads(path.read_text(encoding="utf-8"))
        rows = payload if isinstance(payload, list) else payload.get("records", [])
        return [self.record(AssetFeedbackRecord.model_validate({**row, "source": "json_import"})) for row in rows]

    def import_csv(self, path: Path) -> list[AssetFeedbackRecord]:
        imported = []
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                imported.append(self.record(_record_from_flat_row(row, "csv_import")))
        return imported

    def import_benchmark_review(self, review_csv: Path, metadata_json: Path) -> list[AssetFeedbackRecord]:
        metadata = json.loads(metadata_json.read_text(encoding="utf-8"))
        mapping = {item["candidate_id"]: item for item in metadata.get("resolver_mapping", [])}
        imported = []
        with review_csv.open("r", encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                rating = _optional_int(row.get("relevance_rating"))
                if rating is None:
                    continue
                actual = mapping.get(row.get("candidate_id", ""))
                if actual is None:
                    continue
                scores = actual.get("scores") or {}
                snapshot = AssetDecisionSnapshot(
                    lexical_score=float(scores.get("lexical_score") or 0.0),
                    embedding_score=float(scores.get("visual_similarity") or 0.0),
                    quality_score=float(scores.get("quality_score") or 0.0),
                    duplicate_penalty=float(scores.get("duplicate_penalty") or 0.0),
                    final_score=float(scores.get("final_score") or 0.0),
                    ranking_config_version=str(metadata.get("ranking_config_version") or "benchmark-unversioned-v1"),
                    embedding_model_id=metadata.get("embedding_model_id"),
                    embedding_model_revision=metadata.get("embedding_model_revision"),
                    preprocessing_version=metadata.get("preprocessing_version"),
                )
                imported.append(self.record(AssetFeedbackRecord(
                    visual_intent_id=str(row.get("intent_id") or "unknown"),
                    asset_candidate_id=str(actual.get("provider_asset_id") or row.get("candidate_id")),
                    video_id=str(row.get("video_id") or "benchmark"),
                    scene_id=str(row.get("scene_id") or row.get("intent_id") or "unknown"),
                    action=AssetDecisionAction.SELECTED if _as_bool(scores.get("selected")) else AssetDecisionAction.REJECTED,
                    human_rating=rating,
                    flags=_flags_from_row(row),
                    provider=str(actual.get("provider") or "unknown"),
                    visual_role=str(row.get("visual_role") or "unknown"),
                    content_bucket=str(row.get("category") or "unknown"),
                    evidence_status=str(row.get("evidence_status") or "unknown"),
                    story_position=str(row.get("story_position") or "unknown"),
                    candidate_type=str(actual.get("resolver") or "unknown"),
                    snapshot=snapshot,
                    source="benchmark_import",
                )))
        return imported

    def report(self) -> dict[str, Any]:
        latest = self.repository.latest_records()
        return {
            "overall": _metrics(latest),
            "by_provider": _group_metrics(latest, "provider"),
            "by_visual_role": _group_metrics(latest, "visual_role"),
            "by_content_bucket": _group_metrics(latest, "content_bucket"),
            "by_evidence_status": _group_metrics(latest, "evidence_status"),
            "by_story_position": _group_metrics(latest, "story_position"),
            "by_candidate_type": _group_metrics(latest, "candidate_type"),
        }

    def recommend_weights(self, minimum_labelled_samples: int = 20) -> list[WeightRecommendation]:
        labelled = [item for item in self.repository.latest_records() if item.human_rating is not None]
        if len(labelled) < minimum_labelled_samples:
            return []
        recommendations = []
        rules = [
            ("era_penalty", "increase", "wrong_era", 0.15),
            ("entity_weight", "increase", "wrong_entity", 0.15),
            ("authority_weight", "increase", "misleading_evidence", 0.10),
            ("generic_stock_boost", "decrease", "generic_visual", 0.20),
        ]
        for parameter, direction, flag_name, threshold in rules:
            rate = sum(bool(getattr(item.flags, flag_name)) for item in labelled) / len(labelled)
            if rate >= threshold:
                recommendations.append(WeightRecommendation(
                    parameter=parameter, direction=direction,
                    reason=f"{flag_name} rate {rate:.1%} exceeds {threshold:.0%} threshold",
                    evidence_rate=round(rate, 4), labelled_samples=len(labelled),
                ))
        return recommendations

    def create_proposed_config(
        self,
        current_version_id: str,
        current_weights: dict[str, float],
        recommendations: list[WeightRecommendation],
    ) -> RankingConfigVersion:
        proposed = dict(current_weights)
        for recommendation in recommendations:
            current = float(proposed.get(recommendation.parameter, 0.0))
            delta = 0.05 if recommendation.direction == "increase" else -0.05
            proposed[recommendation.parameter] = round(max(0.0, current + delta), 4)
        return self.config_store.append(RankingConfigVersion(
            parent_version_id=current_version_id,
            weights=proposed,
            status="PROPOSED",
            reason="Offline human-feedback recommendation; requires explicit operator activation.",
        ))


def snapshot_from_candidate(candidate: Any, diagnostics: dict[str, Any]) -> AssetDecisionSnapshot:
    verification = candidate.verification_result or {}
    global_components = candidate.decision_trace.get("global_sequence", {}).get("components", {})
    authority = getattr(candidate.evidence_authority, "value", str(candidate.evidence_authority))
    return AssetDecisionSnapshot(
        lexical_score=float(candidate.lexical_score),
        embedding_score=float(candidate.visual_similarity),
        entity_score=_match_score(verification.get("entity_match")),
        action_score=_match_score(verification.get("action_match")),
        era_score=0.0 if verification.get("era_conflict") else (1.0 if verification else 0.5),
        quality_score=float(candidate.quality_score),
        authority_score=1.0 if authority in {"PRIMARY_SOURCE", "AUTHORITATIVE_ARCHIVE"} else 0.0,
        vlm_score=float(candidate.vlm_score),
        duplicate_penalty=float(candidate.duplicate_penalty),
        diversity_penalty=abs(float(global_components.get("provider_concentration_penalty", 0.0))) + abs(float(global_components.get("repetitive_role_penalty", 0.0))),
        final_score=float(candidate.final_score),
        ranking_config_version=str(
            candidate.decision_trace.get("global_sequence", {}).get(
                "ranking_config_version", "asset-resolver-v2-phase4-v1"
            )
        ),
        embedding_model_id=diagnostics.get("embedding_model_id"),
        embedding_model_revision=diagnostics.get("embedding_model_revision"),
        preprocessing_version=diagnostics.get("preprocessing_version"),
        vlm_model_id=diagnostics.get("vlm_model_id"),
    )


def _record_from_flat_row(row: dict[str, Any], source: Literal["csv_import"]) -> AssetFeedbackRecord:
    snapshot_payload = json.loads(row.get("snapshot") or "{}") if isinstance(row.get("snapshot"), str) else row.get("snapshot", {})
    snapshot_payload.setdefault("ranking_config_version", row.get("ranking_config_version") or "import-unversioned-v1")
    return AssetFeedbackRecord(
        visual_intent_id=str(row.get("visual_intent_id") or "unknown"),
        asset_candidate_id=str(row.get("asset_candidate_id") or "unknown"),
        video_id=str(row.get("video_id") or "unknown"),
        scene_id=str(row.get("scene_id") or "unknown"),
        action=AssetDecisionAction(str(row.get("action") or "selected").lower()),
        human_rating=_optional_int(row.get("human_rating")), flags=_flags_from_row(row),
        reviewer_notes=row.get("reviewer_notes") or None, reviewer_id=row.get("reviewer_id") or None,
        provider=str(row.get("provider") or "unknown"), visual_role=str(row.get("visual_role") or "unknown"),
        content_bucket=str(row.get("content_bucket") or "unknown"), evidence_status=str(row.get("evidence_status") or "unknown"),
        story_position=str(row.get("story_position") or "unknown"), candidate_type=str(row.get("candidate_type") or "unknown"),
        snapshot=AssetDecisionSnapshot.model_validate(snapshot_payload), source=source,
    )


def _flags_from_row(row: dict[str, Any]) -> AssetFeedbackFlags:
    return AssetFeedbackFlags(**{name: _as_bool(row.get(name)) for name in AssetFeedbackFlags.model_fields})


def _metrics(records: list[AssetFeedbackRecord]) -> dict[str, float | int | None]:
    labelled = [record for record in records if record.human_rating is not None]
    count = len(labelled)
    return {
        "records": len(records), "labelled_records": count,
        "mean_human_rating": round(sum(record.human_rating or 0 for record in labelled) / count, 3) if count else None,
        "usable_rate": round(sum((record.human_rating or 0) >= 2 for record in labelled) / count, 4) if count else None,
        "wrong_entity_rate": _flag_rate(labelled, "wrong_entity"),
        "wrong_era_rate": _flag_rate(labelled, "wrong_era"),
        "generic_rate": _flag_rate(labelled, "generic_visual"),
        "misleading_evidence_rate": _flag_rate(labelled, "misleading_evidence"),
        "replacement_rate": round(sum(record.action == AssetDecisionAction.REPLACED for record in records) / len(records), 4) if records else None,
    }


def _group_metrics(records: list[AssetFeedbackRecord], field_name: str) -> dict[str, dict[str, float | int | None]]:
    groups: dict[str, list[AssetFeedbackRecord]] = defaultdict(list)
    for record in records:
        groups[str(getattr(record, field_name) or "unknown")].append(record)
    return {key: _metrics(values) for key, values in sorted(groups.items())}


def _flag_rate(records: list[AssetFeedbackRecord], field_name: str) -> float | None:
    return round(sum(bool(getattr(record.flags, field_name)) for record in records) / len(records), 4) if records else None


def _optional_int(value: Any) -> int | None:
    if value in (None, ""):
        return None
    return int(value)


def _as_bool(value: Any) -> bool:
    return value is True or str(value).strip().lower() in {"1", "true", "yes", "y"}


def _match_score(value: Any) -> float:
    if value is True:
        return 1.0
    if value is False:
        return 0.0
    return 0.5
