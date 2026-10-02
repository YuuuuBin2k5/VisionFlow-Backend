from __future__ import annotations

import asyncio

from production.asset_library import AssetLibraryRecord, InMemoryAssetLibrary, JsonAssetLibrary
from production.contracts import VisualIntent
from production.license_gate import LicenseDecision
from production.stock_pipeline import (
    EvidenceAuthority,
    EvidenceStatus,
    FederatedStockResolver,
    NormalizedAssetCandidate,
    StockProvider,
    to_legacy_candidate,
)


def intent(role="process"):
    return VisualIntent(
        id="intent", scene_id="scene", visual_role=role,
        description="ancient tomb", search_query_en="ancient tomb",
        subjects=["ancient tomb"], shot_preferences=[],
    )


def record(asset_id="library", metadata="ancient tomb", **overrides):
    values = dict(
        asset_key=f"loc:{asset_id}", provider="loc", provider_asset_id=asset_id,
        source_url=f"https://loc/{asset_id}", download_url=f"https://loc/{asset_id}.mp4",
        preview_url=f"https://loc/{asset_id}.jpg", storage_ref=f"visionflow/library/{asset_id}.mp4",
        creator="LOC creator", collection="LOC", license_id="Public Domain",
        license_url="https://loc/rights", rights_status="NORMALIZED",
        license_decision=LicenseDecision.ALLOW.value,
        width=1920, height=1080, duration_sec=6, metadata_text=metadata,
    )
    values.update(overrides)
    return AssetLibraryRecord(**values)


def provider_candidate(asset_id="external"):
    return NormalizedAssetCandidate(
        provider="pexels", provider_asset_id=asset_id,
        source_url=f"https://source/{asset_id}", preview_url=f"https://preview/{asset_id}",
        download_url=f"https://download/{asset_id}", creator="creator", collection="Pexels",
        width=1920, height=1080, duration_sec=8, license_id="Pexels License",
        license_url="https://pexels/license", attribution_text="Credit: creator",
        rights_holder="creator", commercial_use_allowed=True,
        derivatives_allowed=True, attribution_required=True,
        metadata_text="ancient tomb",
    )


class CountingProvider(StockProvider):
    name = "pexels"

    def __init__(self, candidates):
        self.candidates = candidates
        self.calls = 0

    async def search(self, query, limit):
        self.calls += 1
        return self.candidates

    def normalize(self, raw):
        raise NotImplementedError

    async def download(self, candidate, destination, *, preview=False):
        destination.write_bytes(b"video")
        return destination


def test_strong_library_asset_is_found_before_external_api():
    provider = CountingProvider([provider_candidate()])
    library = InMemoryAssetLibrary([record()])
    resolver = FederatedStockResolver([provider], asset_library=library)
    results, diagnostics = asyncio.run(resolver.candidates_for_intent(intent()))
    assert results[0].provider_asset_id == "library"
    assert provider.calls == 0
    assert diagnostics["asset_library_hit"] is True
    assert diagnostics["providers_searched"] == []


def test_weak_library_asset_does_not_block_better_provider_search():
    provider = CountingProvider([provider_candidate("better")])
    library = InMemoryAssetLibrary([record(metadata="unrelated ocean")])
    resolver = FederatedStockResolver([provider], asset_library=library)
    results, diagnostics = asyncio.run(resolver.candidates_for_intent(intent()))
    assert provider.calls > 0
    assert results[0].provider_asset_id == "better"
    assert diagnostics["asset_library_hit"] is False
    assert diagnostics["asset_library_fallback_reason"] == "NO_STRONG_REUSABLE_ASSET"


def test_embedding_model_version_mismatch_is_not_silently_reused():
    library = InMemoryAssetLibrary([record(
        embedding=[1.0, 0.0], embedding_model_id="clip-a",
        embedding_model_revision="rev-1", preprocessing_version="prep-1",
    )])
    matches, diagnostics = library.search(
        intent(), query_embedding=[1.0, 0.0], model_id="clip-b",
        model_revision="rev-1", preprocessing_version="prep-1",
    )
    assert matches == []
    assert diagnostics["asset_library_incompatible_embedding_versions"] == 1


def test_usage_count_and_history_are_updated():
    stored = record(usage_count=1)
    library = InMemoryAssetLibrary([stored])
    library.mark_used(stored.asset_key, video_id="video-2", scene_id="scene-2")
    updated = library.list_records()[0]
    assert updated.usage_count == 2
    assert updated.video_ids == ["video-2"]
    assert updated.scene_ids == ["scene-2"]
    assert updated.last_used is not None


def test_materialization_reuses_storage_object_without_provider_download(monkeypatch):
    stored = record()
    library = InMemoryAssetLibrary([stored])
    selected = library.search(intent())[0][0].candidate

    class Storage:
        def object_exists(self, storage_ref): return True
        def presigned_download(self, storage_ref): return f"https://storage/{storage_ref}"

    monkeypatch.setattr("production.artifact_storage.get_artifact_storage", lambda: Storage())
    resolver = FederatedStockResolver([], asset_library=library)
    storage_ref, url = asyncio.run(resolver.materialize_finalist(selected, "video-2", "scene-2"))
    assert storage_ref == stored.storage_ref
    assert url.endswith(stored.storage_ref)
    assert library.list_records()[0].usage_count == 1
    assert selected.decision_trace["asset_library_materialization"] == "REUSED_STORAGE_OBJECT"


def test_recent_repeat_penalty_prefers_fresh_equivalent_asset():
    repeated = record("repeated", usage_count=5, last_used="2026-09-30T00:00:00+00:00")
    fresh = record("fresh")
    library = InMemoryAssetLibrary([repeated, fresh])
    matches, _ = library.search(intent())
    assert matches[0].candidate.provider_asset_id == "fresh"
    assert matches[1].repetition_penalty > 0


def test_exact_real_evidence_can_be_reused_without_recent_penalty():
    evidence = record(
        "evidence", usage_count=10, last_used="2026-09-30T00:00:00+00:00",
        evidence_status=EvidenceStatus.REAL_EVIDENCE.value,
        evidence_authority=EvidenceAuthority.AUTHORITATIVE_ARCHIVE.value,
    )
    matches, _ = InMemoryAssetLibrary([evidence]).search(intent("evidence"))
    assert matches[0].repetition_penalty == 0
    assert matches[0].candidate.evidence_status == EvidenceStatus.REAL_EVIDENCE


def test_rights_provenance_and_versions_persist_in_durable_library(tmp_path):
    library = JsonAssetLibrary(tmp_path / "library" / "assets.json")
    item = provider_candidate("persisted")
    item.local_path = "visionflow/library/persisted.mp4"
    item.embedding = [0.1, 0.2]
    item.frame_hashes = ["abc"]
    library.upsert_candidate(
        item, video_id="video-1", scene_id="scene-1",
        model_id="clip", model_revision="rev", preprocessing_version="prep",
    )
    restored = library.list_records()[0]
    assert restored.provider == "pexels"
    assert restored.source_url == item.source_url
    assert restored.license_id == "Pexels License"
    assert restored.license_url == "https://pexels/license"
    assert restored.attribution_text == "Credit: creator"
    assert restored.rights_holder == "creator"
    assert restored.commercial_use_allowed is True
    assert restored.derivatives_allowed is True
    assert restored.attribution_required is True
    assert restored.embedding_model_id == "clip"
    assert restored.embedding_model_revision == "rev"
    assert restored.preprocessing_version == "prep"
    assert restored.usage_count == 1


def test_library_diagnostics_do_not_change_renderer_contract():
    library = InMemoryAssetLibrary([record()])
    match = library.search(intent())[0][0].candidate
    renderer = to_legacy_candidate(match).model_dump(mode="json")
    assert renderer["provider"] == "pexels_stock"
    assert "asset_library_key" not in renderer
    assert "usage_count" not in renderer


def test_asset_library_is_not_enabled_for_other_channels():
    from production.channel_profile import channel_profile_registry

    assert channel_profile_registry.get_profile("goc_chiem_nghiem_yuubin").asset_library_enabled is True
    assert channel_profile_registry.get_profile("asinmochii_boni").asset_library_enabled is False
