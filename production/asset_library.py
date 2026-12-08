"""Durable reusable asset memory, separate from provider TTL caches."""
from __future__ import annotations

import json
import math
import os
import threading
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Sequence

from production.contracts import VisualIntent
from production.license_gate import LicenseDecision, LicenseGate
from production.tenant_scope import scoped_path

if TYPE_CHECKING:
    from production.stock_pipeline import NormalizedAssetCandidate


DEFAULT_LIBRARY_PATH = Path(__file__).resolve().parent / ".asset_library_storage" / "assets.json"


@dataclass
class AssetLibraryRecord:
    asset_key: str
    provider: str
    provider_asset_id: str
    source_url: str
    download_url: str
    preview_url: str
    storage_ref: str
    creator: str = ""
    collection: str = ""
    license_id: str = ""
    license_url: str = ""
    attribution_text: str = ""
    rights_status: str = ""
    rights_holder: str = ""
    commercial_use_allowed: bool | None = None
    derivatives_allowed: bool | None = None
    attribution_required: bool | None = None
    share_alike: bool | None = None
    third_party_warning: bool = False
    license_decision: str = LicenseDecision.MANUAL_REVIEW.value
    rights_revalidation_required: bool = False
    width: int = 0
    height: int = 0
    duration_sec: float = 0.0
    media_type: str = "video"
    frame_hashes: list[str] = field(default_factory=list)
    embedding: list[float] | None = None
    embedding_model_id: str = ""
    embedding_model_revision: str = ""
    preprocessing_version: str = ""
    evidence_status: str = "CONTEXT_ONLY"
    evidence_authority: str = "GENERAL_STOCK"
    visual_concepts: list[str] = field(default_factory=list)
    human_review: dict[str, Any] = field(default_factory=dict)
    metadata_text: str = ""
    usage_count: int = 0
    last_used: str | None = None
    video_ids: list[str] = field(default_factory=list)
    scene_ids: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=lambda: _utc_now())
    updated_at: str = field(default_factory=lambda: _utc_now())


@dataclass(frozen=True)
class AssetLibrarySearchResult:
    candidate: NormalizedAssetCandidate
    score: float
    base_score: float
    repetition_penalty: float


class AssetLibrary(ABC):
    @abstractmethod
    def list_records(self) -> list[AssetLibraryRecord]: ...

    @abstractmethod
    def save_record(self, record: AssetLibraryRecord) -> None: ...

    def search(
        self,
        intent: VisualIntent,
        *,
        query_embedding: Sequence[float] | None = None,
        model_id: str = "",
        model_revision: str = "",
        preprocessing_version: str = "",
        limit: int = 5,
        rights_revalidator: Callable[[AssetLibraryRecord], bool] | None = None,
    ) -> tuple[list[AssetLibrarySearchResult], dict[str, Any]]:
        from production.stock_pipeline import EvidenceStatus, NormalizedAssetCandidate

        results: list[AssetLibrarySearchResult] = []
        incompatible_versions = 0
        rights_skipped = 0
        desired_text = " ".join([
            intent.search_query_en, intent.description, *intent.subjects, *intent.actions,
            intent.setting or "", *intent.shot_preferences,
        ])
        desired_tokens = _tokens(desired_text)
        evidence_intent = intent.visual_role.lower() in {"document", "evidence"}
        for record in self.list_records():
            if record.license_decision != LicenseDecision.ALLOW.value or not record.storage_ref:
                rights_skipped += 1
                continue
            if record.rights_revalidation_required and not (
                rights_revalidator and rights_revalidator(record)
            ):
                rights_skipped += 1
                continue
            lexical = _lexical_similarity(desired_tokens, _tokens(record.metadata_text))
            visual = 0.0
            if query_embedding is not None:
                compatible = (
                    record.embedding is not None
                    and record.embedding_model_id == model_id
                    and record.embedding_model_revision == model_revision
                    and record.preprocessing_version == preprocessing_version
                    and len(record.embedding) == len(query_embedding)
                )
                if not compatible:
                    incompatible_versions += 1
                    continue
                visual = _cosine(query_embedding, record.embedding or [])
                base_score = 0.65 * visual + 0.35 * lexical
            else:
                base_score = lexical
            exact_evidence = evidence_intent and record.evidence_status == EvidenceStatus.REAL_EVIDENCE.value
            penalty = 0.0 if exact_evidence else min(0.25, record.usage_count * 0.03 + (0.08 if record.last_used else 0.0))
            score = max(0.0, base_score - penalty)
            candidate = NormalizedAssetCandidate(
                provider=record.provider, provider_asset_id=record.provider_asset_id,
                source_url=record.source_url, preview_url=record.preview_url,
                download_url=record.download_url, creator=record.creator,
                collection=record.collection, width=record.width, height=record.height,
                duration_sec=record.duration_sec, media_type=record.media_type,
                license_id=record.license_id, license_url=record.license_url,
                attribution_text=record.attribution_text,
                rights_status=record.rights_status,
                rights_holder=record.rights_holder,
                commercial_use_allowed=record.commercial_use_allowed,
                derivatives_allowed=record.derivatives_allowed,
                attribution_required=record.attribution_required,
                share_alike=record.share_alike,
                third_party_warning=record.third_party_warning,
                license_decision=LicenseDecision(record.license_decision),
                evidence_status=record.evidence_status,
                evidence_authority=record.evidence_authority,
                frame_hashes=list(record.frame_hashes), embedding=list(record.embedding) if record.embedding else None,
                lexical_score=lexical, visual_similarity=visual, final_score=score,
                quality_score=min(1.0, (record.width * record.height) / (1080 * 1920)),
                metadata_text=record.metadata_text, local_path=record.storage_ref,
                prepared_path=record.storage_ref,
                decision_trace={"asset_library_key": record.asset_key, "asset_library_repetition_penalty": penalty},
            )
            results.append(AssetLibrarySearchResult(candidate, score, base_score, penalty))
        results.sort(key=lambda item: item.score, reverse=True)
        return results[:limit], {
            "asset_library_records_scanned": len(self.list_records()),
            "asset_library_candidates": len(results),
            "asset_library_incompatible_embedding_versions": incompatible_versions,
            "asset_library_rights_skipped": rights_skipped,
        }

    def upsert_candidate(
        self,
        candidate: NormalizedAssetCandidate,
        *,
        video_id: str,
        scene_id: str,
        model_id: str = "",
        model_revision: str = "",
        preprocessing_version: str = "",
    ) -> None:
        if LicenseGate().evaluate(candidate) != LicenseDecision.ALLOW or not candidate.local_path:
            return
        key = f"{candidate.provider}:{candidate.provider_asset_id}"
        existing = next((item for item in self.list_records() if item.asset_key == key), None)
        now = _utc_now()
        record = existing or AssetLibraryRecord(
            asset_key=key, provider=candidate.provider,
            provider_asset_id=candidate.provider_asset_id, source_url=candidate.source_url,
            download_url=candidate.download_url, preview_url=candidate.preview_url,
            storage_ref=candidate.local_path,
        )
        record.storage_ref = candidate.local_path
        record.creator = candidate.creator
        record.collection = candidate.collection
        record.license_id = candidate.license_id
        record.license_url = candidate.license_url
        record.attribution_text = candidate.attribution_text
        record.rights_status = candidate.rights_status
        record.rights_holder = candidate.rights_holder
        record.commercial_use_allowed = candidate.commercial_use_allowed
        record.derivatives_allowed = candidate.derivatives_allowed
        record.attribution_required = candidate.attribution_required
        record.share_alike = candidate.share_alike
        record.third_party_warning = candidate.third_party_warning
        record.license_decision = LicenseDecision.ALLOW.value
        record.rights_revalidation_required = bool(candidate.third_party_warning or not candidate.license_url)
        record.width, record.height = candidate.width, candidate.height
        record.duration_sec, record.media_type = candidate.duration_sec, candidate.media_type
        record.frame_hashes = list(candidate.frame_hashes)
        record.embedding = list(candidate.embedding) if candidate.embedding else None
        record.embedding_model_id = model_id if candidate.embedding else ""
        record.embedding_model_revision = model_revision if candidate.embedding else ""
        record.preprocessing_version = preprocessing_version if candidate.embedding else ""
        record.evidence_status = candidate.evidence_status.value
        record.evidence_authority = candidate.evidence_authority.value
        record.visual_concepts = sorted(_tokens(candidate.metadata_text))[:50]
        review = candidate.decision_trace.get("human_review")
        if isinstance(review, dict):
            record.human_review = dict(review)
        record.metadata_text = candidate.metadata_text
        record.usage_count += 1
        record.last_used = now
        record.video_ids = list(dict.fromkeys([*record.video_ids, video_id]))[-50:]
        record.scene_ids = list(dict.fromkeys([*record.scene_ids, scene_id]))[-100:]
        record.updated_at = now
        self.save_record(record)

    def mark_used(self, asset_key: str, *, video_id: str, scene_id: str) -> None:
        record = next((item for item in self.list_records() if item.asset_key == asset_key), None)
        if record is None:
            return
        record.usage_count += 1
        record.last_used = _utc_now()
        record.video_ids = list(dict.fromkeys([*record.video_ids, video_id]))[-50:]
        record.scene_ids = list(dict.fromkeys([*record.scene_ids, scene_id]))[-100:]
        record.updated_at = record.last_used
        self.save_record(record)


class InMemoryAssetLibrary(AssetLibrary):
    def __init__(self, records: Sequence[AssetLibraryRecord] | None = None):
        self._records = {record.asset_key: record for record in (records or [])}

    def list_records(self) -> list[AssetLibraryRecord]:
        return list(self._records.values())

    def save_record(self, record: AssetLibraryRecord) -> None:
        self._records[record.asset_key] = record


class JsonAssetLibrary(AssetLibrary):
    """Small-corpus durable store; intentionally not a TTL cache."""

    def __init__(self, path: Path | None = None):
        configured = os.getenv("VISIONFLOW_ASSET_LIBRARY_PATH")
        self._base_path = path or (Path(configured) if configured else DEFAULT_LIBRARY_PATH)
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        return scoped_path(self._base_path)

    def list_records(self) -> list[AssetLibraryRecord]:
        with self._lock:
            if not self.path.exists():
                return []
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8"))
                return [AssetLibraryRecord(**item) for item in payload.get("assets", [])]
            except (OSError, ValueError, TypeError):
                return []

    def save_record(self, record: AssetLibraryRecord) -> None:
        with self._lock:
            records = {item.asset_key: item for item in self.list_records()}
            records[record.asset_key] = record
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(
                json.dumps({"schema_version": 1, "assets": [asdict(item) for item in records.values()]}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temporary.replace(self.path)


def _tokens(text: str) -> set[str]:
    import re
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def _lexical_similarity(desired: set[str], actual: set[str]) -> float:
    return len(desired & actual) / max(1, min(10, len(desired)))


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    denominator = math.sqrt(sum(value * value for value in left)) * math.sqrt(sum(value * value for value in right))
    if not denominator:
        return 0.0
    return max(0.0, min(1.0, sum(a * b for a, b in zip(left, right)) / denominator))


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()
