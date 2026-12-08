from __future__ import annotations

import asyncio
import json
import pytest

from production.asset_benchmark import (
    BenchmarkCandidate,
    BenchmarkIntentResult,
    BenchmarkReport,
    HumanReview,
    export_report,
    summarize_human_labels,
)
from production.contracts import VisualIntent
from production.stock_pipeline import (
    DAY_SECONDS,
    EvidenceStatus,
    FederatedStockResolver,
    JsonTTLCache,
    NormalizedAssetCandidate,
    PixabayProvider,
    StockProvider,
    VisualEmbeddingService,
    ResolverBudget,
    candidate_hash_distance,
    classify_evidence_status,
    embedding_cache_key,
    expand_retrieval_intent,
    global_rerank,
    to_legacy_candidate,
    write_credits_manifest,
)


def candidate(provider="pixabay", asset_id="1", score=0.5, creator="creator", phash=None):
    return NormalizedAssetCandidate(
        provider=provider, provider_asset_id=asset_id,
        source_url=f"https://source/{asset_id}", preview_url=f"https://preview/{asset_id}.jpg",
        download_url=f"https://media/{asset_id}.mp4", creator=creator,
        width=1080, height=1920, duration_sec=8, metadata_text="roman bronze artifact melting",
        lexical_score=score, quality_score=1, final_score=score, phash=phash,
        license_id="Pixabay Content License", license_url="https://license.test/", attribution_text="Test attribution",
        collection="Test collection",
    )


class FakeProvider(StockProvider):
    def __init__(self, name, values=None, failure=None):
        self.name, self.values, self.failure = name, values or [], failure

    async def search(self, query, limit):
        if self.failure:
            raise self.failure
        return [candidate(self.name, f"{item.provider_asset_id}-{query}") for item in self.values]

    def normalize(self, raw):
        return candidate(self.name, str(raw["id"]))

    async def download(self, candidate, destination, *, preview=False):
        destination.write_bytes(b"not-a-real-video")
        return destination


class FakeEmbedding(VisualEmbeddingService):
    model_id = "fake-model"
    model_revision = "revision-1"
    preprocessing_version = "test-v1"

    def embed_text(self, text):
        return [1.0, 0.0]

    def embed_image(self, image):
        return [1.0, 0.0] if image == b"good" else [0.0, 1.0]


def intent():
    return VisualIntent(
        id="vi-1", scene_id="scene-1", description="Roman bronze artifact melting in archaeological workshop",
        search_query_en="Roman bronze artifact", subjects=["Roman bronze artifact"], actions=["melting"],
        setting="archaeological workshop", shot_preferences=["close-up"],
        must_avoid=["modern factory", "medieval armor"], visual_role="EVIDENCE",
    )


def test_pixabay_provider_normalization():
    item = PixabayProvider(api_key="key").normalize({
        "id": 42, "pageURL": "https://pixabay.com/videos/id-42/", "user": "Ada",
        "tags": "roman, bronze", "duration": 12,
        "videos": {"large": {"url": "https://cdn/video.mp4", "thumbnail": "https://cdn/thumb.jpg", "width": 1920, "height": 1080}},
    })
    assert item.provider == "pixabay"
    assert item.provider_asset_id == "42"
    assert item.license_id == "Pixabay Content License"
    assert item.attribution_text == "Video by Ada on Pixabay"


def test_missing_pixabay_key_skips_without_http(monkeypatch):
    provider = PixabayProvider(api_key="")
    monkeypatch.delenv("PIXABAY_API_KEY", raising=False)
    provider.api_key = ""
    assert asyncio.run(provider.search("roman", 20)) == []


def test_pixabay_retries_one_rate_limit_response(monkeypatch, tmp_path):
    class Response:
        def __init__(self, status_code, headers, payload):
            self.status_code = status_code
            self.headers = headers
            self.content = json.dumps(payload).encode()
            self._payload = payload

        def raise_for_status(self):
            assert self.status_code < 400

        def json(self):
            return self._payload

    responses = iter([
        Response(429, {"Retry-After": "0", "X-RateLimit-Reset": "0"}, {}),
        Response(200, {"X-RateLimit-Remaining": "99"}, {"hits": []}),
    ])
    monkeypatch.setattr("production.stock_pipeline.requests.get", lambda *args, **kwargs: next(responses))
    provider = PixabayProvider(
        api_key="key",
        cache=JsonTTLCache(tmp_path / "pixabay.json"),
        min_request_interval_sec=0,
    )

    assert asyncio.run(provider.search("roman", 20)) == []
    assert provider.rate_limit_remaining == 99


def test_cache_is_reused_for_at_least_24_hours(tmp_path, monkeypatch):
    cache = JsonTTLCache(tmp_path / "cache.json", ttl_seconds=1)
    assert cache.ttl_seconds == DAY_SECONDS
    cache.put("query", [{"id": 1}])
    assert cache.get("query") == [{"id": 1}]


def test_provider_failure_isolated_when_other_provider_has_results():
    failing = FakeProvider("pexels", failure=RuntimeError("down"))
    healthy = FakeProvider("pixabay", [candidate(asset_id="ok")])
    results, diagnostics = asyncio.run(FederatedStockResolver([failing, healthy]).candidates_for_intent(intent(), 20))
    assert results
    assert all(item.provider == "pixabay" for item in results)
    assert diagnostics["provider_errors"]


def test_query_expansion_is_structured_and_does_not_mutate_intent():
    source = intent()
    original = source.model_dump()
    expanded = expand_retrieval_intent(source)
    assert 3 <= len(expanded.queries) <= 5
    assert expanded.entity == ["Roman bronze artifact"]
    assert "modern factory" in expanded.negative_concepts
    assert source.model_dump() == original


def test_query_expansion_does_not_invent_factual_content():
    source = VisualIntent(
        id="safe", scene_id="safe-scene", description="Roman furnace excavation",
        search_query_en="Roman furnace excavation", subjects=["Roman furnace"],
        actions=["excavation"], shot_preferences=["wide"],
    )
    expanded = expand_retrieval_intent(source)
    combined = " ".join(expanded.queries).lower()
    for unsupported in ("roman sword", "female potter", "night scene", "battle", "specific artifact"):
        assert unsupported not in combined


def test_visual_score_can_change_ranking(monkeypatch):
    provider = FakeProvider("pixabay", [candidate(asset_id="bad"), candidate(asset_id="good")])
    resolver = FederatedStockResolver([provider], embedding_service=FakeEmbedding(), top_k=5)

    class Response:
        def __init__(self, content): self.content = content
        def raise_for_status(self): pass

    monkeypatch.setattr("production.stock_pipeline.requests.get", lambda url, **kwargs: Response(b"good" if "good" in url else b"bad"))
    results, diagnostics = asyncio.run(resolver.candidates_for_intent(intent(), 20))
    assert diagnostics["visual_ranking"] is True
    assert "good" in results[0].provider_asset_id


def test_same_asset_rejected_and_near_duplicate_penalized():
    first = candidate(asset_id="same", score=.9, phash="0000000000000000")
    duplicate = candidate(asset_id="same", score=1.0, phash="0000000000000000")
    near = candidate(asset_id="near", score=.8, phash="0000000000000001")
    distinct = candidate(asset_id="distinct", score=.7, creator="other", phash="ffffffffffffffff")
    selected = global_rerank([[first], [duplicate, near, distinct]])
    assert selected[0] is first
    assert selected[1] is distinct


def test_multi_frame_hashes_detect_duplicate_when_middle_hash_differs():
    left = candidate(asset_id="left", phash="ffffffffffffffff")
    right = candidate(asset_id="right", phash="eeeeeeeeeeeeeeee")
    left.frame_hashes = ["0000000000000000", "ffffffffffffffff"]
    right.frame_hashes = ["0000000000000001", "eeeeeeeeeeeeeeee"]
    assert candidate_hash_distance(left, right) == 1


def test_diversity_does_not_replace_much_stronger_evidence():
    strong = candidate("pexels", "strong", .95, "same")
    weak = candidate("pixabay", "weak", .40, "other")
    selected = global_rerank([[candidate("pexels", "one", .8, "same")], [strong, weak]])
    assert selected[1] is strong


def test_generic_stock_is_context_only_and_legacy_contract_hides_internal_fields():
    internal = candidate()
    assert internal.evidence_status == EvidenceStatus.CONTEXT_ONLY
    legacy = to_legacy_candidate(internal).model_dump(mode="json")
    assert legacy["provider"] == "pexels_stock"
    for internal_field in ("embedding", "final_score", "segment_start_sec", "attribution_text"):
        assert internal_field not in legacy


def test_legacy_enum_does_not_overwrite_actual_pixabay_provenance():
    internal = candidate(provider="pixabay", asset_id="px-42", creator="Pixabay Creator")
    legacy = to_legacy_candidate(internal)
    assert legacy.provider == "pexels_stock"
    assert legacy.provenance["provider"] == "pixabay"
    assert legacy.provenance["creator"] == "Pixabay Creator"
    assert legacy.provenance["original_url"] == internal.source_url
    assert legacy.provenance["license_id"] == internal.license_id


def test_evidence_status_never_promotes_generic_stock_from_similarity():
    for provider in ("pexels", "pixabay", "pexels_stock"):
        assert classify_evidence_status(provider, {"visual_similarity": 1.0}) == EvidenceStatus.CONTEXT_ONLY
    assert classify_evidence_status("fal_ai") == EvidenceStatus.ILLUSTRATIVE_RECONSTRUCTION
    assert classify_evidence_status("user_source", {"evidence_verified": True}) == EvidenceStatus.REAL_EVIDENCE


def test_embedding_cache_key_is_model_and_frame_specific():
    base = embedding_cache_key("pixabay", "1", "frame-0", "model-a", "rev-1", "prep-1")
    assert base != embedding_cache_key("pixabay", "1", "frame-1", "model-a", "rev-1", "prep-1")
    assert base != embedding_cache_key("pixabay", "1", "frame-0", "model-b", "rev-1", "prep-1")
    assert base != embedding_cache_key("pixabay", "1", "frame-0", "model-a", "rev-2", "prep-1")
    assert base != embedding_cache_key("pixabay", "1", "frame-0", "model-a", "rev-1", "prep-2")


@pytest.mark.parametrize(
    "failing_name",
    ["pexels", "pixabay", "wikimedia", "nasa", "loc", "internet_archive"],
)
def test_each_provider_timeout_is_isolated(failing_name):
    failing = FakeProvider(failing_name, failure=TimeoutError("timeout"))
    other = "pixabay" if failing_name != "pixabay" else "pexels"
    healthy = FakeProvider(other, [candidate(other, "healthy")])
    results, diagnostics = asyncio.run(FederatedStockResolver([failing, healthy]).candidates_for_intent(intent()))
    assert results and all(item.provider == other for item in results)
    assert any(error.startswith(failing_name) for error in diagnostics["provider_errors"])


def test_thumbnail_and_embedding_failure_fall_back_without_losing_candidates(monkeypatch):
    provider = FakeProvider("pixabay", [candidate(asset_id="still-usable")])
    resolver = FederatedStockResolver([provider], embedding_service=FakeEmbedding())
    monkeypatch.setattr("production.stock_pipeline.requests.get", lambda *args, **kwargs: (_ for _ in ()).throw(TimeoutError()))
    results, diagnostics = asyncio.run(resolver.candidates_for_intent(intent()))
    assert results
    assert diagnostics["visual_embedding_mode"] == "FALLBACK_LEXICAL"
    assert diagnostics["embedding_fallback_reason"] == "FRAME_DOWNLOAD_FAILED"


def test_embedding_failure_does_not_remove_candidate(monkeypatch):
    class BrokenEmbedding(FakeEmbedding):
        def embed_text(self, text): raise RuntimeError("model failed")
    provider = FakeProvider("pixabay", [candidate(asset_id="usable")])
    results, diagnostics = asyncio.run(FederatedStockResolver([provider], embedding_service=BrokenEmbedding()).candidates_for_intent(intent()))
    assert results
    assert diagnostics["visual_embedding_mode"] == "FALLBACK_LEXICAL"
    assert diagnostics["embedding_fallback_reason"] == "MODEL_LOAD_FAILED"


def test_image_embedding_failure_has_specific_reason(monkeypatch):
    class BrokenImageEmbedding(FakeEmbedding):
        def embed_image(self, image): raise RuntimeError("image embedding failed")

    class Response:
        content = b"image"
        def raise_for_status(self): pass

    monkeypatch.setattr("production.stock_pipeline.requests.get", lambda *args, **kwargs: Response())
    provider = FakeProvider("pixabay", [candidate(asset_id="usable")])
    results, diagnostics = asyncio.run(FederatedStockResolver(
        [provider], embedding_service=BrokenImageEmbedding(),
    ).candidates_for_intent(intent()))
    assert results
    assert diagnostics["embedding_fallback_reason"] == "EMBEDDING_FAILED"


def test_corrupt_video_and_phash_failure_are_candidate_local(monkeypatch):
    provider = FakeProvider("pixabay", [candidate(asset_id="corrupt"), candidate(asset_id="healthy")])
    monkeypatch.setattr("production.stock_pipeline.image_phash", lambda image: None)

    class Response:
        content = b"image"
        def raise_for_status(self): pass

    monkeypatch.setattr("production.stock_pipeline.requests.get", lambda *args, **kwargs: Response())
    results, diagnostics = asyncio.run(FederatedStockResolver(
        [provider], embedding_service=FakeEmbedding(),
        budget=ResolverBudget(stage_b_top_k=2, max_frames_per_candidate=3),
    ).candidates_for_intent(intent()))
    assert len(results) >= 2
    assert diagnostics["embedding_candidates_scored"] >= 2
    assert all(item.phash is None for item in results)


def test_feature_flag_defaults_to_legacy(monkeypatch):
    from production.asset_resolver import AssetResolver
    monkeypatch.delenv("VISIONFLOW_ASSET_RESOLVER_V2", raising=False)
    assert AssetResolver._v2_enabled(None) is False
    assert AssetResolver._v2_enabled({"asset_resolver_v2": True}) is True

    from production.channel_profile import channel_profile_registry
    assert channel_profile_registry.get_profile("goc_chiem_nghiem_yuubin").asset_resolver_v2 is True
    assert channel_profile_registry.get_profile("asinmochii_boni").asset_resolver_v2 is False


def test_credits_manifest_is_sidecar_and_contains_provenance(tmp_path):
    item = candidate(asset_id="credited")
    item.local_path = "visionflow/production/stock/run/scene/hash.mp4"
    path = write_credits_manifest("run:1", [("scene-1", item)], root=tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["assets"][0]["provider_asset_id"] == "credited"
    assert payload["assets"][0]["provider"] == "pixabay"
    assert payload["assets"][0]["creator"] == item.creator
    assert payload["assets"][0]["source_url"] == item.source_url
    assert payload["assets"][0]["license_id"] == item.license_id
    assert payload["assets"][0]["rights_status"] == item.rights_status
    assert payload["assets"][0]["scene_index"] == "scene-1"
    assert payload["assets"][0]["local_path"] == item.local_path
    assert path.name == "run_1.credits.json"


def test_benchmark_export_has_empty_human_fields_and_no_fabricated_summary(tmp_path):
    report = BenchmarkReport(results=[BenchmarkIntentResult(
        intent_id="bench-1", category="archaeology", visual_intent=intent().model_dump(mode="json"),
        legacy_candidates=[BenchmarkCandidate(rank=1, provider="pexels")],
        v2_candidates=[BenchmarkCandidate(rank=1, provider="pixabay")],
        embedding_mode="FALLBACK_LEXICAL", embedding_fallback_reason="MODEL_NOT_INSTALLED",
    )])
    assert summarize_human_labels(report, "v2") is None
    json_path, csv_path = tmp_path / "report.json", tmp_path / "report.csv"
    export_report(report, json_path, csv_path)
    blind_json_text = json_path.read_text(encoding="utf-8")
    assert json.loads(blind_json_text)["summary"] is None
    assert '"resolver"' not in blind_json_text
    assert '"provider_asset_id"' not in blind_json_text
    review_csv = csv_path.read_text(encoding="utf-8-sig")
    assert "relevance_rating" in review_csv
    assert "misleading_evidence" in review_csv
    assert "resolver" not in review_csv
    assert "provider_asset_id" not in review_csv
    metadata = json.loads((tmp_path / "report.metadata.json").read_text(encoding="utf-8"))
    assert {row["resolver"] for row in metadata["resolver_mapping"]} == {"legacy", "v2"}
    assert all(row["candidate_id"].startswith("candidate-") for row in metadata["resolver_mapping"])
    assert metadata["visual_embedding_mode"] == "FALLBACK_LEXICAL"
    assert metadata["phase2_decision_valid"] is False


def test_benchmark_summary_uses_only_human_labels():
    report = BenchmarkReport(results=[BenchmarkIntentResult(
        intent_id="bench-1", category="artifact", visual_intent={},
        legacy_candidates=[],
        v2_candidates=[
            BenchmarkCandidate(rank=1, review=HumanReview(relevance_rating=3)),
            BenchmarkCandidate(rank=2, review=HumanReview(relevance_rating=2, wrong_era=True, misleading_evidence=True)),
        ],
        embedding_mode="ACTIVE",
    )])
    summary = summarize_human_labels(report, "v2")
    assert summary["top1_mean_relevance"] == 3.0
    assert summary["top3_usable_rate"] == 1.0
    assert summary["wrong_era_rate"] == 0.5
    assert summary["misleading_evidence_rate"] == 0.5


def test_resolver_performance_diagnostics_are_complete():
    resolver = FederatedStockResolver([FakeProvider("pexels", [candidate()])])
    _, diagnostics = asyncio.run(resolver.candidates_for_intent(intent()))
    required = {
        "resolver_total_ms", "provider_search_ms", "stage_a_ms", "embedding_ms",
        "stage_b_ms", "bytes_downloaded", "candidate_count", "frames_processed",
        "cache_hit_rate",
    }
    assert required <= diagnostics.keys()
    assert diagnostics["candidate_count"] > 0
    assert diagnostics["frames_processed"] == 0
    assert 0.0 <= diagnostics["cache_hit_rate"] <= 1.0
