"""Feature-flagged federated stock retrieval and actual-preview ranking.

This module is deliberately internal.  Its models never cross the renderer
boundary; only the selected item is converted to the legacy AssetCandidate.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import math
import os
import re
import tempfile
import time
from urllib.parse import quote
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Sequence

import requests

from production.contracts import AssetCandidate, RightsState, VisualIntent
from production.license_gate import LicenseDecision, LicenseGate
from production.provider_quota import record_provider_quota
from production.visual_verifier import VerificationRisk, VisualVerificationResult, VisualVerifier

logger = logging.getLogger("visionflow.production.stock_pipeline")
DAY_SECONDS = 24 * 60 * 60
DEFAULT_CACHE_PATH = Path(
    os.getenv(
        "VISIONFLOW_STOCK_CACHE_PATH",
        str(Path(__file__).resolve().parent / ".stock_provider_cache.json"),
    )
)
QUERY_EXPANDER_VERSION = "safe-v1"
PREPROCESSING_VERSION = "rgb-center-frame-v1"
PROVIDER_CACHE_VERSION = "stock-provider-v2"


class EvidenceStatus(str, Enum):
    REAL_EVIDENCE = "REAL_EVIDENCE"
    CONTEXT_ONLY = "CONTEXT_ONLY"
    ILLUSTRATIVE_RECONSTRUCTION = "ILLUSTRATIVE_RECONSTRUCTION"


class EvidenceAuthority(str, Enum):
    PRIMARY_SOURCE = "PRIMARY_SOURCE"
    AUTHORITATIVE_ARCHIVE = "AUTHORITATIVE_ARCHIVE"
    GENERAL_STOCK = "GENERAL_STOCK"
    GENERATED = "GENERATED"


class MisleadingEvidenceRisk(str, Enum):
    LOW = "Low"
    MEDIUM = "Medium"
    HIGH = "High"


@dataclass
class RetrievalIntent:
    entity: list[str]
    action: list[str]
    era: list[str]
    material: list[str]
    location_context: list[str]
    shot_type: list[str]
    negative_concepts: list[str]
    visual_prompt: str
    queries: list[str]
    query_expander_version: str = QUERY_EXPANDER_VERSION


@dataclass
class NormalizedAssetCandidate:
    provider: str
    provider_asset_id: str
    source_url: str
    preview_url: str
    download_url: str
    creator: str
    width: int
    height: int
    duration_sec: float
    media_type: str = "video"
    license_id: str = ""
    license_url: str = ""
    attribution_text: str = ""
    rights_status: str = RightsState.APPROVED_STOCK.value
    rights_holder: str = ""
    collection: str = ""
    commercial_use_allowed: bool | None = None
    derivatives_allowed: bool | None = None
    attribution_required: bool | None = None
    share_alike: bool | None = None
    third_party_warning: bool = False
    prominent_branding: bool = False
    identifiable_person_warning: bool = False
    collection_allowlisted: bool | None = None
    date: str = ""
    source_format: str = ""
    access_advisory: str = ""
    download_size_bytes: int | None = None
    lexical_score: float = 0.0
    visual_similarity: float = 0.0
    quality_score: float = 0.0
    phash: str | None = None
    frame_hashes: list[str] = field(default_factory=list)
    embedding: list[float] | None = None
    segment_start_sec: float = 0.0
    segment_end_sec: float = 0.0
    segment_score: float = 0.0
    segment_reason: str = ""
    evidence_status: EvidenceStatus = EvidenceStatus.CONTEXT_ONLY
    evidence_authority: EvidenceAuthority = EvidenceAuthority.GENERAL_STOCK
    license_decision: LicenseDecision = LicenseDecision.MANUAL_REVIEW
    misleading_evidence_risk: MisleadingEvidenceRisk = MisleadingEvidenceRisk.LOW
    vlm_score: float = 0.0
    verification_result: dict[str, Any] = field(default_factory=dict)
    verification_frames: list[bytes] = field(default_factory=list, repr=False)
    media_validation_failed: bool = False
    final_score: float = 0.0
    duplicate_penalty: float = 0.0
    metadata_text: str = ""
    local_path: str | None = None
    prepared_path: str | None = None
    materialized_sha256: str | None = None
    decision_trace: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if isinstance(self.evidence_status, str):
            self.evidence_status = EvidenceStatus(self.evidence_status)
        if isinstance(self.evidence_authority, str):
            self.evidence_authority = EvidenceAuthority(self.evidence_authority)
        if isinstance(self.license_decision, str):
            self.license_decision = LicenseDecision(self.license_decision)
        if isinstance(self.misleading_evidence_risk, str):
            self.misleading_evidence_risk = MisleadingEvidenceRisk(self.misleading_evidence_risk)


@dataclass
class CreditsEntry:
    provider: str
    provider_asset_id: str
    source_url: str
    creator: str
    collection: str
    license_id: str
    license_url: str
    attribution_text: str
    rights_status: str
    evidence_status: str
    evidence_authority: str
    scene_index: str
    local_path: str | None


@dataclass
class CreditsManifest:
    run_id: str
    assets: list[CreditsEntry] = field(default_factory=list)


@dataclass(frozen=True)
class ResolverBudget:
    max_queries_per_intent: int = 5
    max_candidates_per_query: int = 20
    stage_a_candidate_limit: int = 30
    stage_b_top_k: int = 5
    max_frames_per_candidate: int = 3
    provider_timeout_sec: float = 12.0
    vlm_enabled: bool = False
    vlm_top_k: int = 3
    vlm_timeout_sec: float = 20.0
    max_vlm_calls_per_video: int = 24

    @classmethod
    def from_env(cls) -> "ResolverBudget":
        return cls(
            max_queries_per_intent=_bounded_env_int("VISIONFLOW_ASSET_MAX_QUERIES", 5, 1, 5),
            max_candidates_per_query=_bounded_env_int("VISIONFLOW_ASSET_MAX_CANDIDATES_PER_QUERY", 20, 3, 80),
            stage_a_candidate_limit=_bounded_env_int("VISIONFLOW_ASSET_STAGE_A_LIMIT", 30, 5, 100),
            stage_b_top_k=_bounded_env_int("VISIONFLOW_ASSET_STAGE_B_TOP_K", 5, 1, 10),
            max_frames_per_candidate=_bounded_env_int("VISIONFLOW_ASSET_MAX_FRAMES", 3, 1, 5),
            provider_timeout_sec=float(_bounded_env_int("VISIONFLOW_ASSET_PROVIDER_TIMEOUT_SEC", 12, 3, 60)),
            vlm_enabled=os.getenv("VISIONFLOW_ASSET_VLM_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"},
            vlm_top_k=_bounded_env_int("VISIONFLOW_ASSET_VLM_TOP_K", 3, 1, 5),
            vlm_timeout_sec=float(_bounded_env_int("VISIONFLOW_ASSET_VLM_TIMEOUT_SEC", 20, 3, 90)),
            max_vlm_calls_per_video=_bounded_env_int("VISIONFLOW_ASSET_MAX_VLM_CALLS", 24, 1, 100),
        )


class JsonTTLCache:
    def __init__(self, path: Path = DEFAULT_CACHE_PATH, ttl_seconds: int = DAY_SECONDS):
        self.path = path
        self.ttl_seconds = max(DAY_SECONDS, ttl_seconds)
        self._data: dict[str, dict[str, Any]] = {}
        self.hits = 0
        self.misses = 0
        try:
            if path.exists():
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._data = raw
        except Exception as exc:
            logger.warning("Stock cache load failed: %s", type(exc).__name__)

    def get(self, key: str) -> list[dict[str, Any]] | None:
        item = self._data.get(key)
        if not item or time.time() - float(item.get("stored_at", 0)) >= self.ttl_seconds:
            self.misses += 1
            return None
        self.hits += 1
        value = item.get("value")
        return value if isinstance(value, list) else None

    def put(self, key: str, value: list[dict[str, Any]]) -> None:
        self._data[key] = {"stored_at": time.time(), "value": value}
        try:
            self.path.write_text(json.dumps(self._data, ensure_ascii=False), encoding="utf-8")
        except Exception as exc:
            logger.warning("Stock cache save failed: %s", type(exc).__name__)


class StockProvider(ABC):
    name: str

    @abstractmethod
    async def search(self, query: str, limit: int) -> list[NormalizedAssetCandidate]: ...

    def get_candidate(self, candidates: Sequence[NormalizedAssetCandidate], asset_id: str) -> NormalizedAssetCandidate | None:
        return next((item for item in candidates if item.provider_asset_id == asset_id), None)

    @abstractmethod
    def normalize(self, raw: dict[str, Any]) -> NormalizedAssetCandidate: ...

    async def download(self, candidate: NormalizedAssetCandidate, destination: Path, *, preview: bool = False) -> Path:
        url = candidate.preview_url if preview else candidate.download_url
        if not url:
            raise RuntimeError(f"{self.name.upper()}_DOWNLOAD_URL_MISSING")
        response = await asyncio.to_thread(requests.get, url, timeout=(10, 90))
        response.raise_for_status()
        destination.write_bytes(response.content)
        self.bytes_downloaded = int(getattr(self, "bytes_downloaded", 0)) + len(response.content)
        return destination


from production.credential_resolver import ScopedProviderCredential


class PexelsProvider(ScopedProviderCredential, StockProvider):
    credential_provider = "pexels"
    name = "pexels"

    def __init__(self, api_key: str | None = None, cache: JsonTTLCache | None = None, timeout_sec: float = 12):
        self.api_key = api_key or os.getenv("PEXELS_API_KEY", "")
        self.cache = cache or JsonTTLCache()
        self.timeout_sec = timeout_sec
        self.bytes_downloaded = 0

    async def search(self, query: str, limit: int = 20) -> list[NormalizedAssetCandidate]:
        if not self.api_key or self.api_key.startswith("YOUR_"):
            return []
        limit = min(80, max(3, limit))
        key = f"{PROVIDER_CACHE_VERSION}:pexels:{query.lower().strip()}:{limit}"
        cached = self.cache.get(key)
        if cached is not None:
            return [NormalizedAssetCandidate(**item) for item in cached]
        response = await asyncio.to_thread(
            requests.get,
            "https://api.pexels.com/v1/videos/search",
            headers={"Authorization": self.api_key},
            params={"query": query, "per_page": limit, "orientation": "portrait"},
            timeout=self.timeout_sec,
        )
        record_provider_quota(self.name, response.status_code, response.headers)
        if response.status_code == 429:
            raise RuntimeError(f"PEXELS_RATE_LIMITED:{response.headers.get('Retry-After', '')}")
        response.raise_for_status()
        self.bytes_downloaded += len(response.content)
        results = [self.normalize(item) for item in response.json().get("videos", [])]
        self.cache.put(key, [_candidate_dump(item) for item in results])
        return results

    def normalize(self, raw: dict[str, Any]) -> NormalizedAssetCandidate:
        files = [item for item in raw.get("video_files", []) if item.get("file_type") == "video/mp4" and item.get("link")]
        selected = max(files, key=lambda item: (item.get("height", 0), item.get("width", 0)), default={})
        creator = str(raw.get("user", {}).get("name") or "")
        source_url = str(raw.get("url") or "")
        return NormalizedAssetCandidate(
            provider=self.name,
            provider_asset_id=str(raw.get("id") or ""),
            source_url=source_url,
            preview_url=str(raw.get("image") or ""),
            download_url=str(selected.get("link") or ""),
            creator=creator,
            collection="Pexels",
            width=int(selected.get("width") or raw.get("width") or 0),
            height=int(selected.get("height") or raw.get("height") or 0),
            duration_sec=float(raw.get("duration") or 0),
            license_id="Pexels License",
            license_url="https://www.pexels.com/license/",
            attribution_text=f"Video by {creator} on Pexels" if creator else "Video provided by Pexels",
            rights_holder=creator,
            commercial_use_allowed=True,
            derivatives_allowed=True,
            attribution_required=False,
            share_alike=False,
            metadata_text=" ".join([source_url.replace("-", " ").replace("/", " "), creator]),
        )


class PixabayProvider(ScopedProviderCredential, StockProvider):
    credential_provider = "pixabay"
    name = "pixabay"

    def __init__(
        self,
        api_key: str | None = None,
        cache: JsonTTLCache | None = None,
        timeout_sec: float = 12,
        min_request_interval_sec: float = 1.1,
    ):
        self.api_key = api_key or os.getenv("PIXABAY_API_KEY", "")
        self.cache = cache or JsonTTLCache()
        self.rate_limit_remaining: int | None = None
        self.rate_limit_reset: int | None = None
        self.timeout_sec = timeout_sec
        self.min_request_interval_sec = max(0.0, min_request_interval_sec)
        self._request_lock = asyncio.Lock()
        self._next_request_at = 0.0
        self.bytes_downloaded = 0

    async def search(self, query: str, limit: int = 20) -> list[NormalizedAssetCandidate]:
        if not self.api_key or self.api_key.startswith("YOUR_"):
            return []
        limit = min(200, max(3, limit))
        key = f"{PROVIDER_CACHE_VERSION}:pixabay:{query.lower().strip()}:{limit}"
        cached = self.cache.get(key)
        if cached is not None:
            return [NormalizedAssetCandidate(**item) for item in cached]
        response = await self._request(query, limit)
        self.rate_limit_remaining = _optional_int(response.headers.get("X-RateLimit-Remaining"))
        self.rate_limit_reset = _optional_int(response.headers.get("X-RateLimit-Reset"))
        response.raise_for_status()
        self.bytes_downloaded += len(response.content)
        results = [self.normalize(item) for item in response.json().get("hits", [])]
        self.cache.put(key, [_candidate_dump(item) for item in results])
        return results

    async def _request(self, query: str, limit: int):
        """Serialize bursts and retry one provider-directed rate-limit window."""
        async with self._request_lock:
            delay = self._next_request_at - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            for attempt in range(3):
                response = await asyncio.to_thread(
                    requests.get,
                    "https://pixabay.com/api/videos/",
                    params={"key": self.api_key, "q": query, "per_page": limit, "safesearch": "true"},
                    timeout=self.timeout_sec,
                )
                record_provider_quota(self.name, response.status_code, response.headers)
                self.rate_limit_remaining = _optional_int(response.headers.get("X-RateLimit-Remaining"))
                self.rate_limit_reset = _optional_int(response.headers.get("X-RateLimit-Reset"))
                self._next_request_at = time.monotonic() + self.min_request_interval_sec
                if response.status_code != 429:
                    return response
                if attempt < 2:
                    retry_after = _optional_int(response.headers.get("Retry-After"))
                    reset_delay = retry_after or self.rate_limit_reset
                    backoff = (reset_delay + 1) if reset_delay is not None else 5 * (attempt + 1)
                    await asyncio.sleep(max(self.min_request_interval_sec, min(120, backoff)))
            raise RuntimeError(f"PIXABAY_RATE_LIMITED:{self.rate_limit_reset or ''}")

    def normalize(self, raw: dict[str, Any]) -> NormalizedAssetCandidate:
        variants = raw.get("videos", {})
        selected = next((variants.get(name) for name in ("large", "medium", "small") if variants.get(name, {}).get("url")), {})
        creator = str(raw.get("user") or "")
        return NormalizedAssetCandidate(
            provider=self.name,
            provider_asset_id=str(raw.get("id") or ""),
            source_url=str(raw.get("pageURL") or ""),
            preview_url=str(selected.get("thumbnail") or ""),
            download_url=str(selected.get("url") or ""),
            creator=creator,
            collection="Pixabay",
            width=int(selected.get("width") or 0),
            height=int(selected.get("height") or 0),
            duration_sec=float(raw.get("duration") or 0),
            license_id="Pixabay Content License",
            license_url="https://pixabay.com/service/license-summary/",
            attribution_text=f"Video by {creator} on Pixabay" if creator else "Video provided by Pixabay",
            rights_holder=creator,
            commercial_use_allowed=True,
            derivatives_allowed=True,
            attribution_required=False,
            share_alike=False,
            metadata_text=f"{raw.get('tags', '')} {creator}".strip(),
        )


class WikimediaCommonsProvider(StockProvider):
    name = "wikimedia"
    endpoint = "https://commons.wikimedia.org/w/api.php"

    def __init__(self, cache: JsonTTLCache | None = None, timeout_sec: float = 12):
        self.cache = cache or JsonTTLCache()
        self.timeout_sec = timeout_sec
        self.bytes_downloaded = 0

    async def search(self, query: str, limit: int = 20) -> list[NormalizedAssetCandidate]:
        limit = min(50, max(3, limit))
        key = f"{PROVIDER_CACHE_VERSION}:wikimedia:{query.lower().strip()}:{limit}"
        cached = self.cache.get(key)
        if cached is not None:
            return [NormalizedAssetCandidate(**item) for item in cached]
        response = await asyncio.to_thread(
            requests.get,
            self.endpoint,
            params={
                "action": "query", "format": "json", "generator": "search",
                "gsrsearch": query, "gsrnamespace": 6, "gsrlimit": limit,
                "prop": "imageinfo", "iiprop": "url|size|mime|mediatype|extmetadata",
                "iiurlwidth": 960, "iiextmetadatalanguage": "en",
            },
            headers={"User-Agent": "VisionFlow/2.0 asset-retrieval"},
            timeout=self.timeout_sec,
        )
        response.raise_for_status()
        self.bytes_downloaded += len(response.content)
        pages = response.json().get("query", {}).get("pages", {})
        results = [self.normalize(page) for page in pages.values() if page.get("imageinfo")]
        self.cache.put(key, [_candidate_dump(item) for item in results])
        return results

    def normalize(self, raw: dict[str, Any]) -> NormalizedAssetCandidate:
        info = (raw.get("imageinfo") or [{}])[0]
        metadata = info.get("extmetadata") or {}
        def meta(name: str) -> str:
            return _strip_html(str((metadata.get(name) or {}).get("value") or ""))
        title = str(raw.get("title") or info.get("canonicaltitle") or "")
        mime = str(info.get("mime") or "")
        media_type = "video" if mime.startswith("video/") or str(info.get("mediatype", "")).upper() == "VIDEO" else "image"
        license_id = meta("LicenseShortName") or meta("UsageTerms") or meta("License")
        license_lower = license_id.lower()
        known_reusable = any(term in license_lower for term in ("public domain", "cc0", "cc by", "cc-by"))
        creator = meta("Artist") or str(info.get("user") or "")
        source_url = str(info.get("descriptionurl") or f"https://commons.wikimedia.org/wiki/{title.replace(' ', '_')}")
        download_url = str(info.get("url") or "")
        return NormalizedAssetCandidate(
            provider=self.name,
            provider_asset_id=str(raw.get("pageid") or title),
            source_url=source_url,
            preview_url=str(info.get("thumburl") or download_url),
            download_url=download_url,
            creator=creator,
            collection="Wikimedia Commons",
            width=int(info.get("width") or 0),
            height=int(info.get("height") or 0),
            duration_sec=float(info.get("duration") or (6 if media_type == "image" else 0)),
            media_type=media_type,
            license_id=license_id,
            license_url=meta("LicenseUrl"),
            attribution_text=meta("Credit") or f"{title} — {creator}".strip(" —"),
            rights_status="NORMALIZED",
            rights_holder=creator,
            commercial_use_allowed=True if known_reusable else None,
            derivatives_allowed=True if known_reusable else None,
            attribution_required="public domain" not in license_lower and "cc0" not in license_lower,
            share_alike="by-sa" in license_lower or "by sa" in license_lower,
            evidence_authority=EvidenceAuthority.AUTHORITATIVE_ARCHIVE,
            metadata_text=" ".join(filter(None, [title, meta("ImageDescription"), meta("Categories"), creator])),
        )


class NASAMediaProvider(StockProvider):
    name = "nasa"
    endpoint = "https://images-api.nasa.gov/search"

    def __init__(self, cache: JsonTTLCache | None = None, timeout_sec: float = 12):
        self.cache = cache or JsonTTLCache()
        self.timeout_sec = timeout_sec
        self.bytes_downloaded = 0

    async def search(self, query: str, limit: int = 20) -> list[NormalizedAssetCandidate]:
        limit = min(20, max(3, limit))
        key = f"{PROVIDER_CACHE_VERSION}:nasa:{query.lower().strip()}:{limit}"
        cached = self.cache.get(key)
        if cached is not None:
            return [NormalizedAssetCandidate(**item) for item in cached]
        response = await asyncio.to_thread(
            requests.get, self.endpoint,
            params={"q": query, "media_type": "image,video", "page_size": limit},
            timeout=self.timeout_sec,
        )
        response.raise_for_status()
        self.bytes_downloaded += len(response.content)
        items = response.json().get("collection", {}).get("items", [])
        results = [self.normalize(raw) for raw in items]
        self.cache.put(key, [_candidate_dump(item) for item in results])
        return results

    async def download(self, candidate: NormalizedAssetCandidate, destination: Path, *, preview: bool = False) -> Path:
        if not preview and "images-api.nasa.gov/asset/" in candidate.download_url:
            manifest_response = await asyncio.to_thread(requests.get, candidate.download_url, timeout=self.timeout_sec)
            manifest_response.raise_for_status()
            self.bytes_downloaded += len(manifest_response.content)
            urls = [
                entry.get("href") for entry in manifest_response.json().get("collection", {}).get("items", [])
                if entry.get("href")
            ]
            preferred = (".mp4", ".webm", ".mov") if candidate.media_type == "video" else (".jpg", ".jpeg", ".png", ".tif", ".tiff")
            resolved = next((
                str(item) for suffix in preferred for item in urls
                if str(item).lower().split("?")[0].endswith(suffix)
            ), "")
            if not resolved:
                raise RuntimeError("NASA_MEDIA_DERIVATIVE_MISSING")
            candidate.download_url = resolved
        return await super().download(candidate, destination, preview=preview)

    def normalize(self, raw: dict[str, Any]) -> NormalizedAssetCandidate:
        data = (raw.get("data") or [{}])[0]
        links = raw.get("links") or []
        asset_urls = raw.get("asset_urls") or []
        media_type = str(data.get("media_type") or "image").lower()
        preferred_extensions = (".mp4", ".webm", ".mov") if media_type == "video" else (".jpg", ".jpeg", ".png", ".tif", ".tiff")
        download_url = next((
            str(item) for suffix in preferred_extensions for item in asset_urls
            if str(item).lower().split("?")[0].endswith(suffix)
        ), str(raw.get("href") or ""))
        preview_url = next((str(item.get("href")) for item in links if item.get("href") and item.get("rel") == "preview"), "")
        description = str(data.get("description") or data.get("description_508") or "")
        keywords = [str(item) for item in (data.get("keywords") or [])]
        combined = " ".join([str(data.get("title") or ""), description, *keywords]).lower()
        third_party = any(term in combined for term in ("third party", "copyright", "courtesy of", "used with permission"))
        prominent_branding = any(term in combined for term in ("logo", "insignia", "seal", "branding"))
        identifiable_person = any(term in combined for term in ("portrait", "astronaut", "crew member", "person pictured"))
        credit = str(data.get("secondary_creator") or data.get("photographer") or data.get("center") or "NASA")
        nasa_id = str(data.get("nasa_id") or "")
        return NormalizedAssetCandidate(
            provider=self.name,
            provider_asset_id=nasa_id,
            source_url=f"https://images.nasa.gov/details/{nasa_id}" if nasa_id else str(raw.get("href") or ""),
            preview_url=preview_url or download_url,
            download_url=download_url,
            creator=credit,
            collection=str(data.get("center") or "NASA Image and Video Library"),
            width=int(data.get("width") or 1920),
            height=int(data.get("height") or 1080),
            duration_sec=float(data.get("duration") or (6 if media_type == "image" else 0)),
            media_type=media_type,
            license_id=str(data.get("license") or "NASA Media Usage Guidelines"),
            license_url="https://www.nasa.gov/nasa-brand-center/images-and-media/",
            attribution_text=f"Credit: {credit}",
            rights_status="NORMALIZED",
            rights_holder=credit,
            third_party_warning=third_party,
            prominent_branding=prominent_branding,
            identifiable_person_warning=identifiable_person,
            evidence_authority=EvidenceAuthority.PRIMARY_SOURCE,
            metadata_text=" ".join([str(data.get("title") or ""), description, *keywords, str(data.get("center") or "")]),
        )


class LibraryOfCongressProvider(StockProvider):
    name = "loc"
    endpoint = "https://www.loc.gov/search/"

    def __init__(self, cache: JsonTTLCache | None = None, timeout_sec: float = 12, max_download_bytes: int = 250 * 1024 * 1024):
        self.cache = cache or JsonTTLCache()
        self.timeout_sec = timeout_sec
        self.max_download_bytes = max_download_bytes
        self.bytes_downloaded = 0

    async def search(self, query: str, limit: int = 20) -> list[NormalizedAssetCandidate]:
        limit = min(25, max(3, limit))
        key = f"{PROVIDER_CACHE_VERSION}:loc:{query.lower().strip()}:{limit}"
        cached = self.cache.get(key)
        if cached is not None:
            return [NormalizedAssetCandidate(**item) for item in cached]
        response = await asyncio.to_thread(
            requests.get, self.endpoint,
            params={"q": query, "fo": "json", "c": limit, "at": "results"},
            headers={"User-Agent": "VisionFlow/2.0 asset-retrieval"}, timeout=self.timeout_sec,
        )
        response.raise_for_status()
        self.bytes_downloaded += len(response.content)
        results = [self.normalize(item) for item in response.json().get("results", [])]
        results = [item for item in results if item.download_url and (item.download_size_bytes or 0) <= self.max_download_bytes]
        self.cache.put(key, [_candidate_dump(item) for item in results])
        return results

    def normalize(self, raw: dict[str, Any]) -> NormalizedAssetCandidate:
        resources = _flatten_loc_resources(raw.get("resources") or [])
        selected = _select_archive_resource(resources, self.max_download_bytes)
        formats = _string_list(raw.get("format") or raw.get("online_format"))
        mime = str(selected.get("mimetype") or selected.get("mime_type") or "")
        source_format = str(selected.get("format") or (formats[0] if formats else ""))
        media_type = "video" if mime.startswith("video/") or any("video" in value.lower() or "film" in value.lower() for value in formats) else "image"
        rights = " ".join(_string_list(raw.get("rights") or raw.get("rights_advisory"))).strip()
        access = " ".join(_string_list(raw.get("access_advisory"))).strip()
        creators = _string_list(raw.get("creator") or raw.get("contributors") or raw.get("contributor_names"))
        collections = _string_list(raw.get("partof") or raw.get("partof_collection"))
        source_url = str(raw.get("id") or raw.get("url") or "")
        asset_id = str(raw.get("item_id") or source_url.rstrip("/").split("/")[-1])
        title = str(raw.get("title") or "")
        description = " ".join(_string_list(raw.get("description") or raw.get("summary")))
        return NormalizedAssetCandidate(
            provider=self.name, provider_asset_id=asset_id, source_url=source_url,
            preview_url=str((raw.get("image_url") or [""])[0] if isinstance(raw.get("image_url"), list) else raw.get("image_url") or selected.get("url") or ""),
            download_url=str(selected.get("url") or selected.get("download") or ""),
            creator=creators[0] if creators else "Library of Congress",
            collection=collections[0] if collections else "Library of Congress",
            width=int(selected.get("width") or 1920), height=int(selected.get("height") or 1080),
            duration_sec=float(selected.get("duration") or (6 if media_type == "image" else 0)),
            media_type=media_type, license_id=rights or "Unknown LOC rights",
            license_url=source_url, attribution_text=f"Library of Congress: {title}".strip(),
            rights_status="NORMALIZED", rights_holder=creators[0] if creators else "",
            third_party_warning=bool(access), evidence_authority=EvidenceAuthority.AUTHORITATIVE_ARCHIVE,
            date=str(raw.get("date") or raw.get("date_issued") or ""), source_format=source_format,
            access_advisory=access, download_size_bytes=_optional_int(str(selected.get("size"))) if selected.get("size") is not None else None,
            metadata_text=" ".join([title, description, rights, access, *formats, *collections]),
        )

    async def download(self, candidate, destination, *, preview=False):
        return await _bounded_provider_download(self, candidate, destination, preview=preview)


class InternetArchiveProvider(StockProvider):
    name = "internet_archive"
    endpoint = "https://archive.org/advancedsearch.php"

    def __init__(
        self,
        allowlisted_collections: Sequence[str] | None = None,
        cache: JsonTTLCache | None = None,
        timeout_sec: float = 12,
        max_download_bytes: int = 250 * 1024 * 1024,
    ):
        configured = os.getenv("VISIONFLOW_IA_ALLOWLISTED_COLLECTIONS", "")
        self.allowlisted_collections = {
            item.strip() for item in (allowlisted_collections or configured.split(",")) if item.strip()
        }
        self.cache = cache or JsonTTLCache()
        self.timeout_sec = timeout_sec
        self.max_download_bytes = max_download_bytes
        self.bytes_downloaded = 0

    async def search(self, query: str, limit: int = 20) -> list[NormalizedAssetCandidate]:
        if not self.allowlisted_collections:
            return []
        limit = min(25, max(3, limit))
        key = f"{PROVIDER_CACHE_VERSION}:ia:{','.join(sorted(self.allowlisted_collections))}:{query.lower().strip()}:{limit}"
        cached = self.cache.get(key)
        if cached is not None:
            return [NormalizedAssetCandidate(**item) for item in cached]
        collection_query = " OR ".join(f"collection:{name}" for name in sorted(self.allowlisted_collections))
        response = await asyncio.to_thread(
            requests.get, self.endpoint,
            params={
                "q": f"({query}) AND ({collection_query}) AND mediatype:(movies OR image)",
                "fl[]": ["identifier", "title", "creator", "description", "collection", "licenseurl", "rights", "date", "mediatype"],
                "rows": limit, "page": 1, "output": "json",
            }, timeout=self.timeout_sec,
        )
        response.raise_for_status()
        self.bytes_downloaded += len(response.content)
        results = [self.normalize(item) for item in response.json().get("response", {}).get("docs", [])]
        self.cache.put(key, [_candidate_dump(item) for item in results])
        return results

    def normalize(self, raw: dict[str, Any]) -> NormalizedAssetCandidate:
        identifier = str(raw.get("identifier") or "")
        collections = _string_list(raw.get("collection"))
        allowed = bool(set(collections) & self.allowlisted_collections)
        license_url = str(raw.get("licenseurl") or "")
        rights = str(raw.get("rights") or "")
        license_id = _license_label_from_url(license_url) or rights or "Unknown Internet Archive rights"
        creator = " ".join(_string_list(raw.get("creator"))) or "Unknown creator"
        media_type = "video" if str(raw.get("mediatype") or "").lower() == "movies" else "image"
        title = str(raw.get("title") or "")
        description = " ".join(_string_list(raw.get("description")))
        return NormalizedAssetCandidate(
            provider=self.name, provider_asset_id=identifier,
            source_url=f"https://archive.org/details/{identifier}",
            preview_url=f"https://archive.org/services/img/{identifier}",
            download_url=f"https://archive.org/metadata/{identifier}",
            creator=creator, collection=collections[0] if collections else "",
            width=1920, height=1080, duration_sec=6 if media_type == "image" else 1,
            media_type=media_type, license_id=license_id, license_url=license_url,
            attribution_text=f"Internet Archive item {identifier} — {creator}",
            rights_status="NORMALIZED", rights_holder=creator,
            collection_allowlisted=allowed, evidence_authority=EvidenceAuthority.AUTHORITATIVE_ARCHIVE,
            date=str(raw.get("date") or ""), source_format=str(raw.get("mediatype") or ""),
            metadata_text=" ".join([title, description, rights, *collections]),
        )

    async def download(self, candidate, destination, *, preview=False):
        if not preview and candidate.download_url.startswith("https://archive.org/metadata/"):
            response = await asyncio.to_thread(requests.get, candidate.download_url, timeout=self.timeout_sec)
            response.raise_for_status()
            self.bytes_downloaded += len(response.content)
            payload = response.json()
            metadata = payload.get("metadata") or {}
            collections = _string_list(metadata.get("collection"))
            if not (set(collections) & self.allowlisted_collections):
                raise RuntimeError("IA_COLLECTION_NOT_ALLOWLISTED")
            metadata_license_url = str(metadata.get("licenseurl") or candidate.license_url or "")
            metadata_rights = str(metadata.get("rights") or "")
            candidate.license_url = metadata_license_url
            candidate.license_id = (
                _license_label_from_url(metadata_license_url)
                or metadata_rights
                or candidate.license_id
            )
            candidate.collection_allowlisted = True
            candidate.license_decision = LicenseGate().evaluate(candidate)
            if candidate.license_decision != LicenseDecision.ALLOW:
                raise RuntimeError("IA_REUSABLE_LICENSE_REQUIRED")
            files = [item for item in payload.get("files", []) if item.get("name") and item.get("private") not in {True, "true"}]
            selected = _select_ia_derivative(files, candidate.media_type, self.max_download_bytes)
            if not selected:
                raise RuntimeError("IA_SAFE_DERIVATIVE_MISSING")
            candidate.download_size_bytes = int(selected.get("size") or 0)
            try:
                candidate.duration_sec = float(selected.get("length") or candidate.duration_sec)
            except (TypeError, ValueError):
                pass
            candidate.download_url = f"https://archive.org/download/{candidate.provider_asset_id}/{quote(str(selected['name']))}"
        return await _bounded_provider_download(self, candidate, destination, preview=preview)


class VisualEmbeddingService(ABC):
    @abstractmethod
    def embed_text(self, text: str) -> list[float]: ...

    @abstractmethod
    def embed_image(self, image: bytes) -> list[float]: ...

    def similarity(self, text_embedding: Sequence[float], image_embedding: Sequence[float]) -> float:
        dot = sum(a * b for a, b in zip(text_embedding, image_embedding))
        denom = math.sqrt(sum(a * a for a in text_embedding)) * math.sqrt(sum(b * b for b in image_embedding))
        return max(0.0, min(1.0, (dot / denom + 1.0) / 2.0)) if denom else 0.0


class OpenClipEmbeddingService(VisualEmbeddingService):
    """Lazy optional OpenCLIP adapter; unavailable models trigger lexical fallback.

    Allowed Phase-1 checkpoint: ViT-B-32 / laion2b_s34b_b79k (MIT code;
    checkpoint provenance documented in production/config/asset_resolver_v2.yaml).
    """
    ALLOWLIST = {("ViT-B-32", "laion2b_s34b_b79k")}

    def __init__(self, model_id: str | None = None, checkpoint: str | None = None):
        self.model_id = model_id or os.getenv("VISIONFLOW_VISUAL_EMBEDDING_MODEL", "ViT-B-32")
        self.checkpoint = checkpoint or os.getenv("VISIONFLOW_VISUAL_EMBEDDING_CHECKPOINT", "laion2b_s34b_b79k")
        self.model_revision = os.getenv("VISIONFLOW_VISUAL_EMBEDDING_REVISION", self.checkpoint)
        self.preprocessing_version = PREPROCESSING_VERSION
        if (self.model_id, self.checkpoint) not in self.ALLOWLIST:
            raise ValueError("VISUAL_EMBEDDING_MODEL_NOT_ALLOWLISTED")
        import open_clip  # optional dependency, loaded only when V2 is enabled
        from PIL import Image
        self._image_cls = Image
        self._torch = __import__("torch")
        self._model, _, self._preprocess = open_clip.create_model_and_transforms(self.model_id, pretrained=self.checkpoint)
        self._tokenizer = open_clip.get_tokenizer(self.model_id)
        self._model.eval()

    def embed_text(self, text: str) -> list[float]:
        with self._torch.no_grad():
            value = self._model.encode_text(self._tokenizer([text]))
            value /= value.norm(dim=-1, keepdim=True)
        return value[0].cpu().tolist()

    def embed_image(self, image: bytes) -> list[float]:
        with self._image_cls.open(io.BytesIO(image)) as opened:
            tensor = self._preprocess(opened.convert("RGB")).unsqueeze(0)
        with self._torch.no_grad():
            value = self._model.encode_image(tensor)
            value /= value.norm(dim=-1, keepdim=True)
        return value[0].cpu().tolist()


def expand_retrieval_intent(intent: VisualIntent) -> RetrievalIntent:
    text = " ".join([intent.description, intent.search_query_en, intent.setting or "", *intent.subjects, *intent.actions])
    lowered = text.lower()
    era_terms = [term for term in ("ancient Roman", "Iron Age", "Bronze Age", "medieval", "prehistoric") if term.lower() in lowered]
    materials = [term for term in ("bronze", "iron", "stone", "wood", "clay", "gold", "silver", "fossil") if term in lowered]
    entity = list(dict.fromkeys(intent.subjects or [intent.search_query_en or intent.description]))[:3]
    actions = list(dict.fromkeys(intent.actions))[:2]
    locations = [intent.setting] if intent.setting else []
    shots = list(dict.fromkeys(intent.shot_preferences))[:2]
    negatives = list(dict.fromkeys(intent.must_avoid))
    core = " ".join(filter(None, [*entity, *actions, *era_terms, *materials, *locations])).strip()
    queries = [intent.search_query_en.strip(), core, " ".join(filter(None, [*entity, *shots])), " ".join(filter(None, [*actions, *materials, *locations])), " ".join(filter(None, [*era_terms, *entity]))]
    base = intent.search_query_en.strip() or core or intent.description.strip()
    queries.extend([f"{base} documentary footage", f"{base} cinematic close up", f"{base} contextual scene"])
    queries = list(dict.fromkeys(q for q in queries if q))[:5]
    visual_prompt = ", ".join(filter(None, [" ".join(shots), core]))
    if negatives:
        visual_prompt += ", no " + ", no ".join(negatives)
    return RetrievalIntent(entity, actions, era_terms, materials, locations, shots, negatives, visual_prompt, queries[:5])


def lexical_score(candidate: NormalizedAssetCandidate, retrieval: RetrievalIntent) -> float:
    desired = _tokens(" ".join([retrieval.visual_prompt, *retrieval.queries]))
    actual = _tokens(candidate.metadata_text)
    negative = _tokens(" ".join(retrieval.negative_concepts))
    if actual & negative:
        return 0.0
    return min(1.0, len(desired & actual) / max(1, min(8, len(desired))))


def image_phash(image: bytes) -> str | None:
    try:
        from PIL import Image
        with Image.open(io.BytesIO(image)) as opened:
            gray = opened.convert("L").resize((9, 8))
            pixels = list(gray.getdata())
        bits = [pixels[row * 9 + col] > pixels[row * 9 + col + 1] for row in range(8) for col in range(8)]
        return f"{sum((1 << index) for index, bit in enumerate(bits) if bit):016x}"
    except Exception:
        return None


def phash_distance(left: str | None, right: str | None) -> int:
    if not left or not right:
        return 64
    try:
        return (int(left, 16) ^ int(right, 16)).bit_count()
    except ValueError:
        return 64


def candidate_hash_distance(left: NormalizedAssetCandidate, right: NormalizedAssetCandidate) -> int:
    left_hashes = left.frame_hashes or ([left.phash] if left.phash else [])
    right_hashes = right.frame_hashes or ([right.phash] if right.phash else [])
    return min((phash_distance(a, b) for a in left_hashes for b in right_hashes), default=64)


def embedding_cache_key(
    provider: str,
    provider_asset_id: str,
    frame_marker: str,
    model_id: str,
    model_revision: str,
    preprocessing_version: str = PREPROCESSING_VERSION,
) -> str:
    raw = "|".join([provider, provider_asset_id, frame_marker, model_id, model_revision, preprocessing_version])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def query_expansion_cache_key(intent: VisualIntent) -> str:
    payload = json.dumps({
        "version": QUERY_EXPANDER_VERSION,
        "description": intent.description, "query": intent.search_query_en,
        "subjects": intent.subjects, "actions": intent.actions, "setting": intent.setting,
        "shots": intent.shot_preferences, "negative": intent.must_avoid,
    }, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def global_rerank(
    candidate_groups: Sequence[Sequence[NormalizedAssetCandidate]],
    intents: Sequence[VisualIntent] | None = None,
    *,
    channel_profile_id: str = "",
) -> list[NormalizedAssetCandidate | None]:
    """Backward-compatible entry point for the Phase-4 sequence optimizer."""
    from production.visual_sequence_optimizer import optimize_visual_sequence

    return optimize_visual_sequence(
        candidate_groups,
        intents,
        channel_profile_id=channel_profile_id,
        # Historical direct callers pass unclassified fixtures. Production V2
        # already filters rights before this stage and passes intents below.
        enforce_rights=intents is not None,
    )


class ProviderRouter:
    """Small policy router; provider adapters remain unaware of editorial intent."""

    SPACE_TERMS = {"space", "astronomy", "nasa", "apollo", "planet", "galaxy", "telescope", "mission", "mars"}
    EVIDENCE_TERMS = {"artifact", "archaeology", "archaeological", "inscription", "excavation", "fossil", "tomb", "burial", "scan", "historical", "historic", "archive", "document", "map", "film"}
    SCIENCE_TERMS = {"laboratory", "scientist", "instrument", "x-ray", "dna", "geology", "technology"}

    def route(self, intent: VisualIntent, available: Sequence[str]) -> list[str]:
        tokens = _tokens(" ".join([intent.description, intent.search_query_en, intent.setting or "", *intent.subjects, *intent.actions]))
        if tokens & self.SPACE_TERMS:
            preferred = ["nasa", "wikimedia", "pexels", "pixabay"]
        elif tokens & self.EVIDENCE_TERMS or intent.visual_role.lower() in {"document", "evidence"}:
            preferred = ["loc", "wikimedia", "internet_archive", "pexels", "pixabay"]
        elif tokens & self.SCIENCE_TERMS:
            preferred = ["nasa", "pexels", "pixabay", "wikimedia"]
        else:
            preferred = ["pexels", "pixabay"]
        ordered = [name for name in preferred if name in available]
        return ordered + [name for name in available if name not in ordered]


class FederatedStockResolver:
    def __init__(
        self,
        providers: Sequence[StockProvider],
        embedding_service: VisualEmbeddingService | None = None,
        top_k: int | None = None,
        budget: ResolverBudget | None = None,
        embedding_fallback_reason: str | None = None,
        license_gate: LicenseGate | None = None,
        provider_router: ProviderRouter | None = None,
        visual_verifier: VisualVerifier | None = None,
        vlm_enabled: bool | None = None,
        vlm_fallback_reason: str | None = None,
        segment_analyzer: Any | None = None,
        asset_preprocessor: Any | None = None,
        segment_intelligence_enabled: bool = False,
        asset_library: Any | None = None,
        asset_library_min_score: float = 0.72,
    ):
        self.providers = list(providers)
        self.embedding_service = embedding_service
        self.budget = budget or ResolverBudget.from_env()
        self.top_k = top_k or self.budget.stage_b_top_k
        self.embedding_fallback_reason = embedding_fallback_reason or (None if embedding_service else "MODEL_NOT_INSTALLED")
        self._embedding_cache: dict[str, list[float]] = {}
        self.license_gate = license_gate or LicenseGate()
        self.provider_router = provider_router or ProviderRouter()
        self.visual_verifier = visual_verifier
        self.vlm_enabled = self.budget.vlm_enabled if vlm_enabled is None else vlm_enabled
        self.vlm_fallback_reason = vlm_fallback_reason
        self._vlm_calls_used = 0
        self.segment_analyzer = segment_analyzer
        self.asset_preprocessor = asset_preprocessor
        self.segment_intelligence_enabled = segment_intelligence_enabled
        self.asset_library = asset_library
        self.asset_library_min_score = asset_library_min_score

    async def candidates_for_intent(
        self,
        intent: VisualIntent,
        per_query: int | None = None,
        *,
        prefer_real_evidence: bool = False,
    ) -> tuple[list[NormalizedAssetCandidate], dict[str, Any]]:
        resolver_started = time.perf_counter()
        bytes_before = sum(int(getattr(provider, "bytes_downloaded", 0)) for provider in self.providers)
        caches = [getattr(provider, "cache", None) for provider in self.providers]
        cache_hits_before = sum(int(getattr(cache, "hits", 0)) for cache in caches if cache is not None)
        cache_misses_before = sum(int(getattr(cache, "misses", 0)) for cache in caches if cache is not None)
        retrieval = expand_retrieval_intent(intent)
        library_candidates: list[NormalizedAssetCandidate] = []
        library_diagnostics: dict[str, Any] = {
            "asset_library_enabled": self.asset_library is not None,
            "asset_library_hit": False,
            "asset_library_fallback_reason": None,
        }
        text_embedding: list[float] | None = None
        if self.asset_library is not None:
            try:
                model_id = str(getattr(self.embedding_service, "model_id", ""))
                model_revision = str(getattr(self.embedding_service, "model_revision", ""))
                preprocessing = str(getattr(self.embedding_service, "preprocessing_version", PREPROCESSING_VERSION))
                if self.embedding_service is not None:
                    text_embedding = await asyncio.to_thread(
                        self.embedding_service.embed_text, retrieval.visual_prompt,
                    )
                matches, search_diagnostics = await asyncio.to_thread(
                    self.asset_library.search,
                    intent,
                    query_embedding=text_embedding,
                    model_id=model_id,
                    model_revision=model_revision,
                    preprocessing_version=preprocessing,
                    limit=self.top_k,
                )
                library_diagnostics.update(search_diagnostics)
                library_candidates = [match.candidate for match in matches]
                if library_candidates and library_candidates[0].final_score >= self.asset_library_min_score:
                    library_diagnostics["asset_library_hit"] = True
                    elapsed_ms = (time.perf_counter() - resolver_started) * 1000
                    return library_candidates, {
                        "asset_resolver_v2_enabled": True,
                        "queries_generated": retrieval.queries,
                        "query_expander_version": retrieval.query_expander_version,
                        "query_expansion_cache_key": query_expansion_cache_key(intent),
                        "providers_searched": [],
                        "candidate_count": len(library_candidates),
                        "provider_errors": [],
                        "license_rejections": [],
                        "misleading_evidence_rejections": [],
                        "vlm_misleading_evidence_rejections": [],
                        "evidence_fallback_reason": None,
                        "visual_ranking": text_embedding is not None,
                        "visual_embedding_mode": "ACTIVE" if text_embedding is not None else "FALLBACK_LEXICAL",
                        "embedding_model_id": model_id or None,
                        "embedding_model_revision": model_revision or None,
                        "preprocessing_version": preprocessing if text_embedding is not None else None,
                        "embedding_candidates_scored": len(library_candidates) if text_embedding is not None else 0,
                        "frames_embedded": 0,
                        "resolver_total_ms": round(elapsed_ms, 3),
                        "provider_search_ms": 0.0,
                        "stage_a_ms": 0.0,
                        "embedding_ms": 0.0,
                        "stage_b_ms": 0.0,
                        "bytes_downloaded": 0,
                        "frames_processed": 0,
                        "cache_hit_rate": 1.0,
                        "embedding_fallback_reason": None if text_embedding is not None else self.embedding_fallback_reason,
                        "visual_verification_mode": "VLM_SKIPPED",
                        "vlm_fallback_reason": "ASSET_LIBRARY_REUSE",
                        "vlm_calls": 0,
                        "resource_budget": asdict(self.budget),
                        "scores": [{
                            "provider": item.provider, "id": item.provider_asset_id,
                            "lexical": item.lexical_score, "visual": item.visual_similarity,
                            "quality": item.quality_score, "vlm": item.vlm_score,
                            "misleading_evidence_risk": item.misleading_evidence_risk.value,
                            "verification": item.verification_result, "final": item.final_score,
                        } for item in library_candidates],
                        **library_diagnostics,
                    }
                library_diagnostics["asset_library_fallback_reason"] = "NO_STRONG_REUSABLE_ASSET"
            except Exception as exc:
                library_diagnostics["asset_library_fallback_reason"] = f"LIBRARY_SEARCH_FAILED:{type(exc).__name__}"
                logger.warning("Asset library search failed; external retrieval continues: %s", type(exc).__name__)
        query_limit = min(per_query or self.budget.max_candidates_per_query, self.budget.max_candidates_per_query)
        queries = retrieval.queries[: self.budget.max_queries_per_intent]
        provider_names = self.provider_router.route(intent, [provider.name for provider in self.providers])
        routed_providers = sorted(self.providers, key=lambda provider: provider_names.index(provider.name))
        tasks = [(provider, query, asyncio.create_task(provider.search(query, query_limit))) for provider in routed_providers for query in queries]
        gathered: list[NormalizedAssetCandidate] = list(library_candidates)
        errors: list[str] = []
        provider_search_started = time.perf_counter()
        for provider, query, task in tasks:
            try:
                gathered.extend(await task)
            except Exception as exc:
                errors.append(f"{provider.name}:{type(exc).__name__}")
                logger.warning("Stock provider %s failed for query %r: %s", provider.name, query, type(exc).__name__)
        provider_search_ms = (time.perf_counter() - provider_search_started) * 1000
        stage_a_started = time.perf_counter()
        deduped: dict[tuple[str, str], NormalizedAssetCandidate] = {}
        license_rejections: list[str] = []
        misleading_rejections: list[str] = []
        for item in gathered:
            aspect = item.width / max(1, item.height)
            if (
                item.width < 640 or item.height < 480 or item.duration_sec <= 0
                or not item.download_url or not 0.4 <= aspect <= 2.0
            ):
                continue
            item.lexical_score = lexical_score(item, retrieval)
            item.license_decision = self.license_gate.evaluate(item)
            if item.license_decision != LicenseDecision.ALLOW:
                license_rejections.append(f"{item.provider}:{item.provider_asset_id}:{item.license_decision.value}")
                continue
            item.evidence_authority = classify_evidence_authority(item.provider)
            item.evidence_status = classify_candidate_evidence(item, intent)
            item.misleading_evidence_risk = assess_misleading_evidence_risk(item, intent)
            if item.misleading_evidence_risk == MisleadingEvidenceRisk.HIGH and _is_evidence_intent(intent):
                misleading_rejections.append(f"{item.provider}:{item.provider_asset_id}:HIGH")
                continue
            item.quality_score = min(1.0, (item.width * item.height) / (1080 * 1920))
            item.final_score = 0.65 * item.lexical_score + 0.35 * item.quality_score
            deduped[(item.provider, item.provider_asset_id)] = item
        stage_a_pool = sorted(deduped.values(), key=lambda item: item.final_score, reverse=True)[: self.budget.stage_a_candidate_limit]
        stage_a = stage_a_pool[: self.top_k]
        stage_a_ms = (time.perf_counter() - stage_a_started) * 1000
        visual_available = False
        embedding_candidates_scored = 0
        frames_embedded = 0
        preview_bytes_downloaded = 0
        stage_b_ms = 0.0
        fallback_reason = self.embedding_fallback_reason
        embedding_started = time.perf_counter()
        if self.embedding_service and stage_a:
            try:
                if text_embedding is None:
                    text_embedding = await asyncio.to_thread(self.embedding_service.embed_text, retrieval.visual_prompt)
                for item in stage_a:
                    preview_phase = "download"
                    try:
                        response = await asyncio.to_thread(requests.get, item.preview_url, timeout=(5, self.budget.provider_timeout_sec))
                        response.raise_for_status()
                        image_bytes = response.content
                        preview_bytes_downloaded += len(image_bytes)
                        item.verification_frames = [image_bytes]
                        thumb_hash = image_phash(image_bytes)
                        if thumb_hash:
                            item.phash = thumb_hash
                            item.frame_hashes = [thumb_hash]
                        preview_phase = "embedding"
                        item.embedding = await self._embed_image_cached(item, "thumbnail", image_bytes)
                        item.visual_similarity = self.embedding_service.similarity(text_embedding, item.embedding)
                        item.final_score = 0.65 * item.visual_similarity + 0.20 * item.lexical_score + 0.15 * item.quality_score
                        embedding_candidates_scored += 1
                    except Exception as exc:
                        fallback_reason = (
                            "PREVIEW_URL_MISSING" if not item.preview_url
                            else "FRAME_DOWNLOAD_FAILED" if preview_phase == "download"
                            else "EMBEDDING_FAILED"
                        )
                        logger.info("Preview ranking skipped for %s:%s (%s)", item.provider, item.provider_asset_id, type(exc).__name__)
                stage_b_started = time.perf_counter()
                frames_embedded = await self._rank_top_k_video_frames(stage_a, text_embedding)
                stage_b_ms = (time.perf_counter() - stage_b_started) * 1000
                visual_available = embedding_candidates_scored > 0 or frames_embedded > 0
                if not visual_available and fallback_reason is None:
                    fallback_reason = "EMBEDDING_FAILED"
            except Exception as exc:
                fallback_reason = "MODEL_LOAD_FAILED" if embedding_candidates_scored == 0 else "EMBEDDING_FAILED"
                logger.warning("Visual embedding unavailable; using lexical ranking: %s", type(exc).__name__)
        embedding_ms = (time.perf_counter() - embedding_started) * 1000
        if prefer_real_evidence:
            for item in stage_a:
                if item.evidence_status == EvidenceStatus.REAL_EVIDENCE:
                    item.final_score = min(1.0, item.final_score + 0.25)
        vlm_diagnostics = await self._verify_finalists(stage_a, intent)
        vlm_misleading_rejections: list[str] = []
        if _is_evidence_intent(intent):
            vlm_misleading_rejections = [
                f"{item.provider}:{item.provider_asset_id}:HIGH"
                for item in stage_a if item.misleading_evidence_risk == MisleadingEvidenceRisk.HIGH
            ]
            stage_a = [
                item for item in stage_a
                if item.misleading_evidence_risk != MisleadingEvidenceRisk.HIGH
            ]
        stage_a.sort(key=lambda item: item.final_score, reverse=True)
        cache_hits = sum(int(getattr(cache, "hits", 0)) for cache in caches if cache is not None) - cache_hits_before
        cache_misses = sum(int(getattr(cache, "misses", 0)) for cache in caches if cache is not None) - cache_misses_before
        cache_lookups = cache_hits + cache_misses
        bytes_downloaded = (
            sum(int(getattr(provider, "bytes_downloaded", 0)) for provider in self.providers)
            - bytes_before
            + preview_bytes_downloaded
        )
        resolver_total_ms = (time.perf_counter() - resolver_started) * 1000
        diagnostics = {
            "asset_resolver_v2_enabled": True,
            "queries_generated": queries,
            "query_expander_version": retrieval.query_expander_version,
            "query_expansion_cache_key": query_expansion_cache_key(intent),
            "providers_searched": provider_names,
            "candidate_count": len(deduped),
            "provider_errors": errors,
            "license_rejections": license_rejections,
            "misleading_evidence_rejections": misleading_rejections,
            "vlm_misleading_evidence_rejections": vlm_misleading_rejections,
            "evidence_fallback_reason": (
                "NO_ELIGIBLE_REAL_EVIDENCE" if prefer_real_evidence and not any(
                    item.evidence_status == EvidenceStatus.REAL_EVIDENCE for item in stage_a
                ) else None
            ),
            "visual_ranking": visual_available,
            "visual_embedding_mode": "ACTIVE" if visual_available else "FALLBACK_LEXICAL",
            "embedding_model_id": getattr(self.embedding_service, "model_id", None) if visual_available else None,
            "embedding_model_revision": getattr(self.embedding_service, "model_revision", None) if visual_available else None,
            "preprocessing_version": getattr(self.embedding_service, "preprocessing_version", None) if visual_available else None,
            "embedding_candidates_scored": embedding_candidates_scored,
            "frames_embedded": frames_embedded,
            "resolver_total_ms": round(resolver_total_ms, 3),
            "provider_search_ms": round(provider_search_ms, 3),
            "stage_a_ms": round(stage_a_ms, 3),
            "embedding_ms": round(embedding_ms, 3),
            "stage_b_ms": round(stage_b_ms, 3),
            "bytes_downloaded": bytes_downloaded,
            "frames_processed": frames_embedded,
            "cache_hit_rate": round(cache_hits / cache_lookups, 4) if cache_lookups else 0.0,
            "embedding_fallback_reason": None if visual_available else fallback_reason,
            **library_diagnostics,
            **vlm_diagnostics,
            "resource_budget": asdict(self.budget),
            "scores": [{
                "provider": item.provider, "id": item.provider_asset_id,
                "lexical": item.lexical_score, "visual": item.visual_similarity,
                "quality": item.quality_score, "vlm": item.vlm_score,
                "misleading_evidence_risk": item.misleading_evidence_risk.value,
                "verification": item.verification_result,
                "final": item.final_score,
            } for item in stage_a],
        }
        return stage_a, diagnostics

    async def _rank_top_k_video_frames(
        self,
        candidates: Sequence[NormalizedAssetCandidate],
        text_embedding: Sequence[float],
    ) -> int:
        """Stage B: inspect multiple real frames only for Stage-A finalists."""
        providers = {provider.name: provider for provider in self.providers}
        embedded_count = 0
        for item in candidates[: self.budget.stage_b_top_k]:
            if item.media_type == "image":
                continue
            provider = providers.get(item.provider)
            if provider is None:
                continue
            try:
                with tempfile.TemporaryDirectory(prefix="vf-stock-rank-") as directory:
                    path = Path(directory) / "candidate.mp4"
                    await provider.download(item, path)
                    frames = await asyncio.to_thread(_sample_video_frames, path, self.budget.max_frames_per_candidate)
                    if not frames:
                        item.media_validation_failed = True
                        continue
                    item.verification_frames = frames
                    scores: list[float] = []
                    frame_hashes: list[str] = []
                    for index, frame in enumerate(frames):
                        embedding = await self._embed_image_cached(item, f"frame-{index}", frame)
                        scores.append(self.embedding_service.similarity(text_embedding, embedding))
                        frame_hash = image_phash(frame)
                        if frame_hash:
                            frame_hashes.append(frame_hash)
                        embedded_count += 1
                    item.visual_similarity = 0.6 * max(scores) + 0.4 * (sum(scores) / len(scores))
                    if frame_hashes:
                        item.frame_hashes = frame_hashes
                        item.phash = frame_hashes[len(frame_hashes) // 2]
                    item.final_score = 0.65 * item.visual_similarity + 0.20 * item.lexical_score + 0.15 * item.quality_score
            except Exception as exc:
                item.media_validation_failed = True
                logger.info("Stage-B frame ranking skipped for %s:%s (%s)", item.provider, item.provider_asset_id, type(exc).__name__)
        return embedded_count

    async def _verify_finalists(
        self,
        candidates: Sequence[NormalizedAssetCandidate],
        intent: VisualIntent,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        base = {
            "visual_verification_mode": "VLM_SKIPPED",
            "vlm_provider": getattr(self.visual_verifier, "provider_name", None),
            "vlm_model_id": getattr(self.visual_verifier, "model_id", None),
            "vlm_model_version": getattr(self.visual_verifier, "model_version", None),
            "vlm_calls": 0,
            "vlm_latency_ms": 0.0,
            "vlm_fallback_reason": None,
        }
        if not self.vlm_enabled:
            base["vlm_fallback_reason"] = "VLM_DISABLED"
            return base
        if self.visual_verifier is None:
            base["vlm_fallback_reason"] = self.vlm_fallback_reason or "VLM_NOT_CONFIGURED"
            return base

        failures = 0
        skipped_no_frames = 0
        for item in candidates[: self.budget.vlm_top_k]:
            if self._vlm_calls_used >= self.budget.max_vlm_calls_per_video:
                base["vlm_fallback_reason"] = "VLM_CALL_BUDGET_EXHAUSTED"
                break
            if item.license_decision != LicenseDecision.ALLOW or item.media_validation_failed:
                continue
            frames = item.verification_frames[: self.budget.max_frames_per_candidate]
            if not frames:
                skipped_no_frames += 1
                continue
            self._vlm_calls_used += 1
            base["vlm_calls"] += 1
            try:
                result = await asyncio.wait_for(
                    asyncio.to_thread(
                        self.visual_verifier.verify,
                        frames,
                        intent,
                        {
                            "provider": item.provider,
                            "media_type": item.media_type,
                            "evidence_status": item.evidence_status.value,
                            "evidence_authority": item.evidence_authority.value,
                        },
                    ),
                    timeout=self.budget.vlm_timeout_sec,
                )
                self._apply_verification(item, result)
            except Exception as exc:
                failures += 1
                logger.warning("VLM finalist verification failed for %s:%s (%s)", item.provider, item.provider_asset_id, type(exc).__name__)

        if base["vlm_calls"] == 0:
            base["vlm_fallback_reason"] = base["vlm_fallback_reason"] or (
                "FRAMES_UNAVAILABLE" if skipped_no_frames else "NO_ELIGIBLE_FINALISTS"
            )
        elif failures:
            base["visual_verification_mode"] = "VLM_FAILED_PARTIAL"
            base["vlm_fallback_reason"] = "VERIFIER_CALL_FAILED"
        else:
            base["visual_verification_mode"] = "VLM_ACTIVE"
        base["vlm_latency_ms"] = round((time.perf_counter() - started) * 1000, 3)
        return base

    @staticmethod
    def _apply_verification(item: NormalizedAssetCandidate, result: VisualVerificationResult) -> None:
        penalty = 0.0
        hard_conflict = (
            result.entity_match is False or result.era_conflict
            or result.modern_object_conflict or result.location_conflict
        )
        if hard_conflict:
            penalty += 0.45
        if result.action_match is False:
            penalty += 0.15
        if result.prominent_text_or_logo:
            penalty += 0.15
        if result.generic_context:
            penalty += 0.10
            item.evidence_status = EvidenceStatus.CONTEXT_ONLY
        if result.misleading_evidence_risk == VerificationRisk.HIGH:
            penalty += 0.50
            item.misleading_evidence_risk = MisleadingEvidenceRisk.HIGH
        elif result.misleading_evidence_risk == VerificationRisk.MEDIUM:
            penalty += 0.15
            item.misleading_evidence_risk = MisleadingEvidenceRisk.MEDIUM
        item.vlm_score = max(0.0, 1.0 - penalty)
        item.final_score = (
            0.0 if result.misleading_evidence_risk == VerificationRisk.HIGH
            else max(0.0, item.final_score - penalty)
        )
        item.verification_result = result.model_dump(mode="json")

    async def _embed_image_cached(self, item: NormalizedAssetCandidate, marker: str, image: bytes) -> list[float]:
        model_id = str(getattr(self.embedding_service, "model_id", "custom"))
        revision = str(getattr(self.embedding_service, "model_revision", "custom"))
        preprocessing = str(getattr(self.embedding_service, "preprocessing_version", PREPROCESSING_VERSION))
        key = embedding_cache_key(item.provider, item.provider_asset_id, marker, model_id, revision, preprocessing)
        if key not in self._embedding_cache:
            self._embedding_cache[key] = await asyncio.to_thread(self.embedding_service.embed_image, image)
        return self._embedding_cache[key]

    async def materialize_finalist(
        self,
        candidate: NormalizedAssetCandidate,
        run_id: str,
        scene_id: str,
        visual_intent: VisualIntent | None = None,
    ) -> tuple[str, str]:
        """Download one selected asset and persist it; never persist provider hotlinks."""
        from production.artifact_storage import get_artifact_storage
        storage = get_artifact_storage()
        library_key = candidate.decision_trace.get("asset_library_key")
        if library_key and candidate.local_path:
            try:
                if storage.object_exists(candidate.local_path):
                    if self.asset_library is not None:
                        self.asset_library.mark_used(library_key, video_id=run_id, scene_id=scene_id)
                    candidate.decision_trace["asset_library_materialization"] = "REUSED_STORAGE_OBJECT"
                    return candidate.local_path, storage.presigned_download(candidate.local_path)
                candidate.decision_trace["asset_library_materialization"] = "STORAGE_OBJECT_MISSING"
            except Exception as exc:
                candidate.decision_trace["asset_library_materialization"] = f"REUSE_FAILED:{type(exc).__name__}"
                logger.warning("Asset library object reuse failed; provider fallback continues: %s", type(exc).__name__)
        provider = next((item for item in self.providers if item.name == candidate.provider), None)
        if provider is None:
            raise RuntimeError("STOCK_PROVIDER_NOT_FOUND")
        with tempfile.TemporaryDirectory(prefix="vf-stock-final-") as directory:
            suffix = _safe_media_suffix(candidate.download_url, candidate.media_type)
            content_type = {
                ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                ".tif": "image/tiff", ".tiff": "image/tiff", ".webm": "video/webm",
                ".mov": "video/quicktime", ".ogv": "video/ogg", ".mp4": "video/mp4",
            }[suffix]
            source_path = Path(directory) / f"source{suffix}"
            await provider.download(candidate, source_path)
            materialized_path = source_path
            if self.segment_intelligence_enabled and candidate.media_type == "video":
                if self.segment_analyzer is None or self.asset_preprocessor is None or visual_intent is None:
                    raise RuntimeError("SEGMENT_INTELLIGENCE_NOT_CONFIGURED")
                original_duration = candidate.duration_sec
                segment_started = time.perf_counter()
                decision = await asyncio.to_thread(
                    self.segment_analyzer.analyze,
                    source_path,
                    original_duration,
                    visual_intent,
                    self.embedding_service,
                )
                segment_analysis_ms = (time.perf_counter() - segment_started) * 1000
                prepared_path = Path(directory) / "prepared.mp4"
                trim_started = time.perf_counter()
                materialized_path = await asyncio.to_thread(
                    self.asset_preprocessor.prepare, source_path, decision, prepared_path,
                )
                trim_ms = (time.perf_counter() - trim_started) * 1000
                candidate.segment_start_sec = decision.segment_start_sec
                candidate.segment_end_sec = decision.segment_end_sec
                candidate.segment_score = decision.segment_score
                candidate.segment_reason = decision.segment_reason
                candidate.duration_sec = decision.segment_end_sec - decision.segment_start_sec
                candidate.decision_trace = {
                    **candidate.decision_trace,
                    "candidate_duration_sec": original_duration,
                    **decision.audit_dict(),
                    "embedding_mode": "ACTIVE" if self.embedding_service else "FALLBACK_LEXICAL",
                    "vlm_mode": "ACTIVE" if candidate.verification_result else "SKIPPED",
                    "segment_analysis_ms": round(segment_analysis_ms, 3),
                    "trim_ms": round(trim_ms, 3),
                }
                suffix, content_type = ".mp4", "video/mp4"
            from production.remote_manifest import sha256_file

            digest = sha256_file(materialized_path)
            storage_ref = f"visionflow/production/stock/{run_id}/{scene_id}/{digest}{suffix}"
            storage.put_file(storage_ref, materialized_path, content_type)
            candidate.local_path = storage_ref
            candidate.prepared_path = storage_ref
            candidate.materialized_sha256 = digest
            if candidate.decision_trace:
                candidate.decision_trace["trim_output_path"] = storage_ref
                logger.info(
                    "Segment selected provider=%s asset=%s start=%.3f end=%.3f score=%.3f mode=%s output=%s",
                    candidate.provider, candidate.provider_asset_id, candidate.segment_start_sec,
                    candidate.segment_end_sec, candidate.segment_score,
                    candidate.decision_trace.get("analysis_mode"), storage_ref,
                )
            if self.asset_library is not None:
                try:
                    self.asset_library.upsert_candidate(
                        candidate,
                        video_id=run_id,
                        scene_id=scene_id,
                        model_id=str(getattr(self.embedding_service, "model_id", "")),
                        model_revision=str(getattr(self.embedding_service, "model_revision", "")),
                        preprocessing_version=str(getattr(self.embedding_service, "preprocessing_version", PREPROCESSING_VERSION)),
                    )
                except Exception as exc:
                    candidate.decision_trace["asset_library_persist"] = f"FAILED:{type(exc).__name__}"
                    logger.warning("Asset library persistence failed without blocking render: %s", type(exc).__name__)
            return storage_ref, storage.presigned_download(storage_ref)


def to_legacy_candidate(item: NormalizedAssetCandidate, materialized_url: str | None = None) -> AssetCandidate:
    from production.render_rights import stock_rights_receipt

    receipt = stock_rights_receipt(item) if materialized_url else None
    return AssetCandidate(
        asset_id=f"{item.provider}_{item.provider_asset_id}",
        source_id=f"{item.provider}_{item.provider_asset_id}",
        provider="pexels_stock",  # legacy internal/render-facing stock enum
        end_sec=item.duration_sec,
        duration_sec=item.duration_sec,
        thumbnail_url=item.preview_url,
        preview_url=item.preview_url,
        media_url=materialized_url or item.download_url,
        storage_ref=item.local_path,
        asset_type="IMAGE" if item.media_type == "image" else "VIDEO",
        technical_quality_score=item.quality_score,
        semantic_score=item.visual_similarity or item.lexical_score,
        composite_score=item.final_score,
        visual_fingerprint=f"phash:{item.phash}" if item.phash else None,
        rights_state=RightsState.APPROVED_STOCK,
        rights_score=1.0,
        score_source="VISUAL_EMBEDDING" if item.visual_similarity else "LEXICAL_FALLBACK",
        provenance={
            "origin": f"{item.provider}_api", "provider": item.provider,
            "provider_asset_id": item.provider_asset_id, "original_url": item.source_url,
            "creator": item.creator, "license_id": item.license_id,
            "license_url": item.license_url, "attribution_text": item.attribution_text,
            "rights_status": item.rights_status, "rights_holder": item.rights_holder,
            "collection": item.collection, "license_decision": item.license_decision.value,
            "evidence_status": item.evidence_status.value,
            "evidence_authority": item.evidence_authority.value,
            "misleading_evidence_risk": item.misleading_evidence_risk.value,
            "third_party_warning": item.third_party_warning,
            "commercial_use_allowed": item.commercial_use_allowed,
            "derivatives_allowed": item.derivatives_allowed,
            "attribution_required": item.attribution_required,
            "share_alike": item.share_alike,
            "prominent_branding": item.prominent_branding,
            "identifiable_person_warning": item.identifiable_person_warning,
            **({"rights_receipt": receipt} if receipt else {}),
        },
        selection_evidence={"lexical_score": item.lexical_score, "visual_similarity": item.visual_similarity, "quality_score": item.quality_score, "final_score": item.final_score},
    )


def write_credits_manifest(run_id: str, selected: Iterable[tuple[str, NormalizedAssetCandidate]], root: Path | None = None) -> Path:
    root = root or Path(os.getenv("VISIONFLOW_CREDITS_DIR", ".media_cache/credits"))
    root.mkdir(parents=True, exist_ok=True)
    manifest = CreditsManifest(run_id=run_id, assets=[CreditsEntry(
        provider=item.provider, provider_asset_id=item.provider_asset_id,
        source_url=item.source_url, creator=item.creator, collection=item.collection,
        license_id=item.license_id,
        license_url=item.license_url, attribution_text=item.attribution_text,
        rights_status=item.rights_status, evidence_status=item.evidence_status.value,
        evidence_authority=item.evidence_authority.value,
        scene_index=scene_id, local_path=item.local_path,
    ) for scene_id, item in selected])
    validate_credits_manifest(manifest)
    path = root / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', run_id)}.credits.json"
    path.write_text(json.dumps(asdict(manifest), ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def validate_credits_manifest(manifest: CreditsManifest) -> None:
    for index, item in enumerate(manifest.assets):
        required = {
            "provider": item.provider, "provider_asset_id": item.provider_asset_id,
            "source_url": item.source_url, "collection": item.collection,
            "license_id": item.license_id, "attribution_text": item.attribution_text,
            "license_url": item.license_url, "rights_status": item.rights_status,
            "evidence_status": item.evidence_status,
            "evidence_authority": item.evidence_authority,
            "scene_index": item.scene_index, "local_path": item.local_path,
        }
        missing = [name for name, value in required.items() if not value]
        if missing:
            raise ValueError(f"CREDITS_MANIFEST_INVALID[{index}]: {','.join(missing)}")


def _tokens(value: str) -> set[str]:
    return {token for token in re.findall(r"[a-z0-9]+", value.lower()) if len(token) > 2}


def _optional_int(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def _candidate_dump(item: NormalizedAssetCandidate) -> dict[str, Any]:
    value = asdict(item)
    value.pop("verification_frames", None)
    value.pop("media_validation_failed", None)
    value.pop("verification_result", None)
    value.pop("vlm_score", None)
    value.pop("prepared_path", None)
    value.pop("decision_trace", None)
    value.pop("segment_score", None)
    value.pop("segment_reason", None)
    value.pop("segment_start_sec", None)
    value.pop("segment_end_sec", None)
    value["evidence_status"] = item.evidence_status.value
    value["evidence_authority"] = item.evidence_authority.value
    value["license_decision"] = item.license_decision.value
    value["misleading_evidence_risk"] = item.misleading_evidence_risk.value
    return value


def _sample_video_frames(path: Path, max_frames: int = 3) -> list[bytes]:
    try:
        import cv2
    except ImportError:
        return []
    capture = cv2.VideoCapture(str(path))
    try:
        frame_count = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
        if frame_count <= 0:
            return []
        frames: list[bytes] = []
        ratios = (0.2, 0.5, 0.8)[:max(1, min(3, max_frames))]
        for ratio in ratios:
            capture.set(cv2.CAP_PROP_POS_FRAMES, max(0, int((frame_count - 1) * ratio)))
            ok, frame = capture.read()
            if ok:
                encoded, buffer = cv2.imencode(".jpg", frame)
                if encoded:
                    frames.append(buffer.tobytes())
        return frames
    finally:
        capture.release()


def classify_evidence_status(provider: str, provenance: dict[str, Any] | None = None) -> EvidenceStatus:
    provenance = provenance or {}
    if provider in {"pexels", "pixabay", "pexels_stock"}:
        return EvidenceStatus.CONTEXT_ONLY
    if provider in {"fal_ai", "generated_media"}:
        return EvidenceStatus.ILLUSTRATIVE_RECONSTRUCTION
    if provider == "user_source" and provenance.get("evidence_verified") is True:
        return EvidenceStatus.REAL_EVIDENCE
    return EvidenceStatus.CONTEXT_ONLY


def classify_evidence_authority(provider: str) -> EvidenceAuthority:
    if provider == "nasa":
        return EvidenceAuthority.PRIMARY_SOURCE
    if provider in {"wikimedia", "loc", "internet_archive"}:
        return EvidenceAuthority.AUTHORITATIVE_ARCHIVE
    if provider in {"fal_ai", "generated_media"}:
        return EvidenceAuthority.GENERATED
    return EvidenceAuthority.GENERAL_STOCK


def classify_candidate_evidence(candidate: NormalizedAssetCandidate, intent: VisualIntent) -> EvidenceStatus:
    if candidate.provider in {"pexels", "pixabay", "pexels_stock"}:
        return EvidenceStatus.CONTEXT_ONLY
    if candidate.provider in {"fal_ai", "generated_media"}:
        return EvidenceStatus.ILLUSTRATIVE_RECONSTRUCTION
    if (
        candidate.provider in {"wikimedia", "nasa", "loc", "internet_archive"}
        and candidate.license_decision == LicenseDecision.ALLOW
        and candidate.lexical_score >= 0.20
        and _is_evidence_intent(intent)
    ):
        return EvidenceStatus.REAL_EVIDENCE
    return EvidenceStatus.CONTEXT_ONLY


def assess_misleading_evidence_risk(
    candidate: NormalizedAssetCandidate,
    intent: VisualIntent,
) -> MisleadingEvidenceRisk:
    if candidate.evidence_status == EvidenceStatus.REAL_EVIDENCE:
        return MisleadingEvidenceRisk.LOW
    if not _is_evidence_intent(intent):
        return MisleadingEvidenceRisk.LOW
    if candidate.provider in {"pexels", "pixabay", "pexels_stock"}:
        if (intent.fact_refs or intent.must_show) and candidate.lexical_score > 0:
            return MisleadingEvidenceRisk.HIGH
        return MisleadingEvidenceRisk.MEDIUM
    return MisleadingEvidenceRisk.MEDIUM


def _is_evidence_intent(intent: VisualIntent) -> bool:
    if intent.visual_role.lower() in {"document", "evidence"}:
        return True
    terms = _tokens(" ".join([intent.description, intent.search_query_en, *intent.subjects, *intent.must_show]))
    return bool(terms & ProviderRouter.EVIDENCE_TERMS) or bool(terms & {"figure", "instrument", "output", "site"})


def _strip_html(value: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", value)).strip()


def _safe_media_suffix(url: str, media_type: str) -> str:
    path = url.lower().split("?", 1)[0]
    allowed = (".jpg", ".jpeg", ".png", ".tif", ".tiff") if media_type == "image" else (".mp4", ".webm", ".mov", ".ogv")
    return next((suffix for suffix in allowed if path.endswith(suffix)), ".jpg" if media_type == "image" else ".mp4")


def _string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value if item is not None]
    return [str(value)]


def _flatten_loc_resources(resources: Sequence[Any]) -> list[dict[str, Any]]:
    flattened: list[dict[str, Any]] = []
    for resource in resources:
        if isinstance(resource, dict):
            if resource.get("url") or resource.get("download"):
                flattened.append(resource)
            for key in ("files", "resources"):
                nested = resource.get(key) or []
                if isinstance(nested, list):
                    flattened.extend(_flatten_loc_resources(nested))
        elif isinstance(resource, list):
            flattened.extend(_flatten_loc_resources(resource))
    return flattened


def _select_archive_resource(resources: Sequence[dict[str, Any]], max_bytes: int) -> dict[str, Any]:
    eligible = []
    for item in resources:
        url = str(item.get("url") or item.get("download") or "")
        size = _optional_int(str(item.get("size"))) if item.get("size") is not None else 0
        if not url or (size and size > max_bytes):
            continue
        path = url.lower().split("?", 1)[0]
        if path.endswith((".mp4", ".webm", ".mov", ".jpg", ".jpeg", ".png", ".tif", ".tiff")):
            priority = next((index for index, suffix in enumerate((".mp4", ".webm", ".jpg", ".jpeg", ".png", ".mov", ".tif", ".tiff")) if path.endswith(suffix)), 99)
            eligible.append((priority, size or max_bytes, item))
    return min(eligible, default=(99, max_bytes, {}), key=lambda row: (row[0], row[1]))[2]


def _select_ia_derivative(files: Sequence[dict[str, Any]], media_type: str, max_bytes: int) -> dict[str, Any] | None:
    video_formats = ("h.264", "mpeg4", "512kb mpeg4", "webm")
    image_formats = ("jpeg", "jpg", "png")
    wanted = video_formats if media_type == "video" else image_formats
    eligible = []
    for item in files:
        size = _optional_int(str(item.get("size"))) or 0
        fmt = str(item.get("format") or "").lower()
        name = str(item.get("name") or "").lower()
        if size > max_bytes or not any(token in fmt or name.endswith(f".{token}") for token in wanted):
            continue
        derivative_priority = 0 if str(item.get("source") or "").lower() == "derivative" else 1
        eligible.append((derivative_priority, size or max_bytes, item))
    return min(eligible, default=None, key=lambda row: (row[0], row[1]))[2] if eligible else None


def _license_label_from_url(url: str) -> str:
    lowered = url.lower()
    if "publicdomain" in lowered or "public-domain" in lowered:
        return "Public Domain"
    if "/zero/" in lowered or "cc0" in lowered:
        return "CC0"
    if "/by-sa/" in lowered:
        return "CC BY-SA"
    if "/by/" in lowered:
        return "CC BY"
    return ""


async def _bounded_provider_download(
    provider: Any,
    candidate: NormalizedAssetCandidate,
    destination: Path,
    *,
    preview: bool = False,
) -> Path:
    url = candidate.preview_url if preview else candidate.download_url
    if not url:
        raise RuntimeError(f"{provider.name.upper()}_DOWNLOAD_URL_MISSING")

    def _download() -> tuple[bytes, int]:
        response = requests.get(url, timeout=(10, 90), stream=True)
        response.raise_for_status()
        declared = _optional_int(response.headers.get("Content-Length")) if hasattr(response, "headers") else None
        if declared and declared > provider.max_download_bytes:
            raise RuntimeError("ARCHIVE_DOWNLOAD_TOO_LARGE")
        if hasattr(response, "iter_content"):
            chunks, total = [], 0
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > provider.max_download_bytes:
                    raise RuntimeError("ARCHIVE_DOWNLOAD_TOO_LARGE")
                chunks.append(chunk)
            return b"".join(chunks), total
        content = response.content
        if len(content) > provider.max_download_bytes:
            raise RuntimeError("ARCHIVE_DOWNLOAD_TOO_LARGE")
        return content, len(content)

    content, total = await asyncio.to_thread(_download)
    destination.write_bytes(content)
    provider.bytes_downloaded += total
    return destination


def _bounded_env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))
