from __future__ import annotations

import asyncio

from production.contracts import VisualIntent
from production.stock_pipeline import (
    EvidenceStatus,
    FederatedStockResolver,
    NormalizedAssetCandidate,
    ResolverBudget,
    StockProvider,
    to_legacy_candidate,
)
from production.visual_verifier import VerificationRisk, VisualVerificationResult, VisualVerifier


def intent() -> VisualIntent:
    return VisualIntent(
        id="vlm-intent", scene_id="scene-1", visual_role="evidence",
        description="ancient Roman inscription being examined",
        search_query_en="ancient Roman inscription",
        subjects=["Roman inscription"], actions=["examining"], setting="archaeological site",
    )


def candidate(asset_id: str, frame: bytes, *, license_id: str = "Pexels License") -> NormalizedAssetCandidate:
    return NormalizedAssetCandidate(
        provider="pexels", provider_asset_id=asset_id,
        source_url=f"https://source/{asset_id}", preview_url=f"https://preview/{asset_id}.jpg",
        download_url=f"https://media/{asset_id}.mp4", creator="creator", collection="Pexels",
        width=1080, height=1920, duration_sec=8, license_id=license_id,
        license_url="https://license/", attribution_text="credit",
        metadata_text="ancient Roman inscription examining",
        verification_frames=[frame], evidence_status=EvidenceStatus.CONTEXT_ONLY,
    )


class StaticProvider(StockProvider):
    name = "pexels"

    def __init__(self, candidates):
        self.candidates = candidates

    async def search(self, query, limit):
        return self.candidates

    def normalize(self, raw):
        raise NotImplementedError

    async def download(self, candidate, destination, *, preview=False):
        destination.write_bytes(b"video")
        return destination


class MockVerifier(VisualVerifier):
    provider_name = "mock-vlm"
    model_id = "mock-model"
    model_version = "v1"

    def __init__(self, outputs=None, fail_frames=None):
        self.outputs = outputs or {}
        self.fail_frames = set(fail_frames or [])
        self.calls = 0

    def verify(self, frames, visual_intent, context):
        self.calls += 1
        marker = frames[0]
        if marker in self.fail_frames:
            raise RuntimeError("mock failure")
        return self.outputs.get(marker, VisualVerificationResult(entity_match=True, confidence=0.9))


def run(candidates, verifier, *, max_calls=24):
    budget = ResolverBudget(vlm_enabled=True, vlm_top_k=5, max_vlm_calls_per_video=max_calls)
    resolver = FederatedStockResolver(
        [StaticProvider(candidates)], visual_verifier=verifier,
        vlm_enabled=True, budget=budget,
    )
    return asyncio.run(resolver.candidates_for_intent(intent()))


def test_wrong_era_candidate_is_penalized_and_correct_entity_stays():
    wrong = candidate("wrong", b"wrong")
    correct = candidate("correct", b"correct")
    verifier = MockVerifier({
        b"wrong": VisualVerificationResult(entity_match=False, era_conflict=True, confidence=0.95),
        b"correct": VisualVerificationResult(entity_match=True, action_match=True, confidence=0.95),
    })
    results, diagnostics = run([wrong, correct], verifier)
    by_id = {item.provider_asset_id: item for item in results}
    assert by_id["wrong"].final_score < by_id["correct"].final_score
    assert by_id["correct"].vlm_score == 1.0
    assert diagnostics["visual_verification_mode"] == "VLM_ACTIVE"
    assert diagnostics["vlm_calls"] == 2


def test_generic_stock_remains_context_and_vlm_cannot_upgrade_it():
    generic = candidate("generic", b"generic")
    verifier = MockVerifier({
        b"generic": VisualVerificationResult(
            entity_match=True, evidence_specificity=1.0, generic_context=False, confidence=1.0,
        ),
    })
    results, _ = run([generic], verifier)
    assert results[0].evidence_status == EvidenceStatus.CONTEXT_ONLY


def test_generic_context_and_misleading_risk_apply_penalties():
    generic = candidate("generic", b"generic")
    verifier = MockVerifier({
        b"generic": VisualVerificationResult(
            entity_match=True, generic_context=True,
            misleading_evidence_risk=VerificationRisk.HIGH, confidence=0.9,
        ),
    })
    results, diagnostics = run([generic], verifier)
    assert results == []
    assert diagnostics["vlm_misleading_evidence_rejections"]


def test_vlm_failure_is_partial_and_does_not_crash_resolver():
    failing = candidate("failing", b"fail")
    healthy = candidate("healthy", b"healthy")
    verifier = MockVerifier(fail_frames={b"fail"})
    results, diagnostics = run([failing, healthy], verifier)
    assert len(results) == 2
    assert diagnostics["visual_verification_mode"] == "VLM_FAILED_PARTIAL"
    assert diagnostics["vlm_fallback_reason"] == "VERIFIER_CALL_FAILED"


def test_vlm_not_called_for_license_rejected_candidate():
    rejected = candidate("rejected", b"rejected", license_id="Unknown")
    verifier = MockVerifier()
    results, diagnostics = run([rejected], verifier)
    assert results == []
    assert verifier.calls == 0
    assert diagnostics["visual_verification_mode"] == "VLM_SKIPPED"


def test_vlm_call_budget_is_respected_across_finalists():
    candidates = [candidate(str(index), f"frame-{index}".encode()) for index in range(4)]
    verifier = MockVerifier()
    _, diagnostics = run(candidates, verifier, max_calls=2)
    assert verifier.calls == 2
    assert diagnostics["vlm_calls"] == 2
    assert diagnostics["vlm_fallback_reason"] == "VLM_CALL_BUDGET_EXHAUSTED"


def test_vlm_disabled_is_observable_and_renderer_contract_unchanged():
    item = candidate("renderer", b"frame")
    resolver = FederatedStockResolver([StaticProvider([item])], vlm_enabled=False)
    results, diagnostics = asyncio.run(resolver.candidates_for_intent(intent()))
    assert diagnostics["visual_verification_mode"] == "VLM_SKIPPED"
    assert diagnostics["vlm_fallback_reason"] == "VLM_DISABLED"
    payload = to_legacy_candidate(results[0]).model_dump(mode="json")
    assert payload["provider"] == "pexels_stock"
    assert "verification_result" not in payload
    assert "vlm_score" not in payload
