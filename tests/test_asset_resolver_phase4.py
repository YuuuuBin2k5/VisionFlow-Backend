from __future__ import annotations

from production.contracts import VisualIntent
from production.license_gate import LicenseDecision
from production.stock_pipeline import (
    EvidenceAuthority,
    EvidenceStatus,
    NormalizedAssetCandidate,
    to_legacy_candidate,
)
from production.visual_sequence_optimizer import VisualSequenceOptimizer


def candidate(
    asset_id: str,
    score: float,
    *,
    provider: str = "pexels",
    creator: str = "creator",
    phash: str = "ffffffffffffffff",
    role: str = "generic context",
    evidence: bool = False,
    embedding=None,
):
    return NormalizedAssetCandidate(
        provider=provider, provider_asset_id=asset_id,
        source_url=f"https://source/{asset_id}", preview_url=f"https://preview/{asset_id}",
        download_url=f"https://download/{asset_id}", creator=creator,
        width=1920, height=1080, duration_sec=8, license_id="Public Domain",
        license_decision=LicenseDecision.ALLOW, final_score=score, phash=phash,
        metadata_text=role, embedding=embedding,
        evidence_status=EvidenceStatus.REAL_EVIDENCE if evidence else EvidenceStatus.CONTEXT_ONLY,
        evidence_authority=EvidenceAuthority.AUTHORITATIVE_ARCHIVE if evidence else EvidenceAuthority.GENERAL_STOCK,
    )


def intent(order: int, role="process", *, callback=False):
    return VisualIntent(
        id=f"intent-{order}", scene_id=f"scene-{order}", shot_order=order,
        visual_role=role, description="object callback" if callback else "historical object",
        search_query_en="historical object", must_show=["object_callback"] if callback else [],
    )


def optimize(groups, intents=None, profile=""):
    return VisualSequenceOptimizer().optimize(
        groups, intents or [intent(index + 1) for index in range(len(groups))],
        channel_profile_id=profile,
    )


def test_strong_real_evidence_is_not_replaced_by_weak_diverse_clip():
    opening = candidate("opening", .85, provider="pexels", phash="0000000000000000")
    evidence = candidate("evidence", .86, provider="pexels", phash="1111111111111111", evidence=True)
    diverse = candidate("diverse", .94, provider="pixabay", phash="ffffffffffffffff")
    selected = optimize([[opening], [evidence, diverse]])
    assert selected[1] is evidence
    assert selected[1].decision_trace["global_sequence"]["components"]["evidence_priority"] > 0


def test_near_duplicate_sequence_is_improved():
    opening = candidate("opening", .9, phash="0000000000000000")
    duplicate = candidate("duplicate", .92, phash="0000000000000001")
    distinct = candidate("distinct", .80, creator="other", phash="ffffffffffffffff")
    selected = optimize([[opening], [duplicate, distinct]])
    assert selected[1] is distinct


def test_rights_and_hard_factual_conflicts_are_not_soft_scored():
    rights_blocked = candidate("blocked", 1.0)
    rights_blocked.license_decision = LicenseDecision.REJECT
    wrong_era = candidate("wrong-era", .99)
    wrong_era.verification_result = {"era_conflict": True, "confidence": .95}
    valid = candidate("valid", .60, phash="1111111111111111")
    selected = optimize([[rights_blocked, wrong_era, valid]])
    assert selected[0] is valid


def test_exact_asset_reuse_is_rejected_without_callback_marker():
    opening = candidate("artifact", .9, phash="0000000000000000")
    repeated = candidate("artifact", 1.0, phash="0000000000000000")
    alternative = candidate("alternative", .6, phash="ffffffffffffffff")
    selected = optimize([[opening], [repeated, alternative]])
    assert selected[1] is alternative


def test_intentional_final_callback_to_opening_asset_is_preserved():
    opening = candidate("artifact", .90, phash="0000000000000000")
    middle = candidate("site", .85, phash="ffffffffffffffff")
    callback = candidate("artifact", .82, phash="0000000000000000")
    alternative = candidate("other", .90, phash="1111111111111111")
    selected = optimize(
        [[opening], [middle], [callback, alternative]],
        [intent(1), intent(2), intent(3, callback=True)],
        "goc_chiem_nghiem_yuubin",
    )
    assert selected[2] is callback
    trace = callback.decision_trace["global_sequence"]
    assert trace["components"]["intentional_callback_adjustment"] == .1
    assert trace["components"]["near_duplicate_penalty"] == 0


def test_provider_concentration_alone_does_not_force_replacement():
    first = candidate("first", .9, provider="pexels")
    stronger = candidate("stronger", .95, provider="pexels", phash="1111111111111111")
    weaker = candidate("weaker", .70, provider="pixabay", phash="2222222222222222")
    selected = optimize([[first], [stronger, weaker]])
    assert selected[1] is stronger


def test_third_repetitive_generic_closeup_is_penalized():
    first = candidate("one", .9, role="generic close-up", phash="1000000000000000")
    second = candidate("two", .9, role="generic close-up", phash="2000000000000000")
    repetitive = candidate("three", .91, role="generic close-up", phash="3000000000000000")
    establishing = candidate("wide", .80, role="wide establishing location", phash="4000000000000000")
    selected = optimize([[first], [second], [repetitive, establishing]])
    assert selected[2] is establishing


def test_mixed_establishing_detail_process_progression_is_preferred_for_yuubin():
    establishing = candidate("location", .85, role="wide establishing location", phash="1000000000000000")
    detail = candidate("detail", .84, role="artifact close-up detail", phash="2000000000000000")
    generic = candidate("generic", .88, role="generic portrait", phash="3000000000000000")
    process = candidate("process", .84, role="excavation process", phash="4000000000000000")
    generic_two = candidate("generic-two", .88, role="generic portrait", phash="5000000000000000")
    selected = optimize(
        [[establishing], [detail, generic], [process, generic_two]],
        [intent(1, "establishing"), intent(2, "detail"), intent(3, "process")],
        "goc_chiem_nghiem_yuubin",
    )
    assert [item.provider_asset_id for item in selected] == ["location", "detail", "process"]


def test_sequence_diagnostics_remain_internal_to_renderer_contract():
    item = candidate("asset", .9)
    selected = optimize([[item]])[0]
    assert "global_sequence" in selected.decision_trace
    renderer = to_legacy_candidate(selected).model_dump(mode="json")
    assert "global_sequence" not in renderer
    assert "decision_trace" not in renderer
    assert renderer["provider"] == "pexels_stock"
