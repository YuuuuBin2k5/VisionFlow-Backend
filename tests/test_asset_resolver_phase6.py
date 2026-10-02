from __future__ import annotations

import csv
import json

import pytest

from production.asset_feedback import (
    AssetDecisionAction,
    AssetDecisionSnapshot,
    AssetFeedbackFlags,
    AssetFeedbackRecord,
    AssetFeedbackService,
    InMemoryAssetFeedbackRepository,
    RankingConfigStore,
    snapshot_from_candidate,
)
from production.stock_pipeline import NormalizedAssetCandidate, to_legacy_candidate


def snapshot(version="rank-v1"):
    return AssetDecisionSnapshot(
        lexical_score=.7, embedding_score=.8, entity_score=1.0,
        action_score=.5, era_score=1.0, quality_score=.9,
        authority_score=1.0, vlm_score=.8, duplicate_penalty=.1,
        diversity_penalty=.05, final_score=.85,
        ranking_config_version=version, embedding_model_id="clip",
        embedding_model_revision="rev-1", preprocessing_version="prep-1",
    )


def feedback(index=1, *, rating=2, flags=None, provider="loc", action=AssetDecisionAction.SELECTED):
    return AssetFeedbackRecord(
        visual_intent_id=f"intent-{index}", asset_candidate_id=f"asset-{index}",
        video_id="video-1", scene_id=f"scene-{index}", action=action,
        human_rating=rating, flags=flags or AssetFeedbackFlags(),
        provider=provider, visual_role="evidence", content_bucket="history",
        evidence_status="REAL_EVIDENCE", story_position="body",
        candidate_type="video", snapshot=snapshot(),
    )


def service(records=None, config_path=None):
    return AssetFeedbackService(
        InMemoryAssetFeedbackRepository(records),
        RankingConfigStore(config_path) if config_path else None,
    )


def test_feedback_revision_is_append_only_and_preserves_score_snapshot():
    original = feedback(rating=None)
    learning = service([original])
    revised = learning.revise(
        original.feedback_id, human_rating=3,
        flags=AssetFeedbackFlags(wrong_era=True), reviewer_id="editor-1",
    )
    events = learning.repository.list_events()
    assert len(events) == 2
    assert events[0].human_rating is None
    assert events[0].snapshot.model_dump() == original.snapshot.model_dump()
    assert revised.revision == 2
    assert revised.previous_event_id == original.event_id
    assert revised.snapshot.ranking_config_version == "rank-v1"


def test_human_rating_and_wrong_era_reports_are_computed_by_dimensions():
    records = [
        feedback(1, rating=3, flags=AssetFeedbackFlags(wrong_era=True), provider="loc"),
        feedback(2, rating=1, flags=AssetFeedbackFlags(wrong_era=False), provider="pexels"),
    ]
    report = service(records).report()
    assert report["overall"]["mean_human_rating"] == 2.0
    assert report["overall"]["usable_rate"] == .5
    assert report["overall"]["wrong_era_rate"] == .5
    assert report["by_provider"]["loc"]["wrong_era_rate"] == 1.0
    assert report["by_visual_role"]["evidence"]["labelled_records"] == 2


def test_weight_recommendations_require_samples_and_never_auto_apply(tmp_path):
    records = [feedback(i, flags=AssetFeedbackFlags(wrong_era=True)) for i in range(4)]
    learning = service(records, tmp_path / "ranking.jsonl")
    assert learning.recommend_weights(minimum_labelled_samples=5) == []
    recommendations = learning.recommend_weights(minimum_labelled_samples=4)
    era = next(item for item in recommendations if item.parameter == "era_penalty")
    assert era.auto_applied is False
    proposed = learning.create_proposed_config("rank-v1", {"era_penalty": .2}, recommendations)
    assert proposed.status == "PROPOSED"
    assert proposed.parent_version_id == "rank-v1"
    assert proposed.weights["era_penalty"] == .25
    assert learning.config_store.list_versions()[0].version_id == proposed.version_id


def test_youtube_analytics_cannot_overwrite_asset_quality_labels():
    original = feedback(rating=3)
    learning = service([original])
    with pytest.raises(ValueError, match="ANALYTICS_CANNOT_SET"):
        learning.attach_secondary_analytics(original.feedback_id, {"views": 1000, "human_rating": 0})
    revised = learning.attach_secondary_analytics(original.feedback_id, {"views": 1000, "retention": .42})
    assert revised.human_rating == 3
    assert revised.secondary_analytics == {"views": 1000, "retention": .42}
    assert learning.repository.list_events()[0].secondary_analytics == {}


def test_json_and_csv_feedback_import(tmp_path):
    base = feedback().model_dump(mode="json")
    json_path = tmp_path / "feedback.json"
    json_path.write_text(json.dumps({"records": [base]}), encoding="utf-8")
    learning = service()
    imported_json = learning.import_json(json_path)
    assert imported_json[0].source == "json_import"

    csv_path = tmp_path / "feedback.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=[
            "visual_intent_id", "asset_candidate_id", "video_id", "scene_id", "action",
            "human_rating", "wrong_entity", "wrong_action", "wrong_era", "generic_visual",
            "near_duplicate", "misleading_evidence", "rights_problem", "provider",
            "visual_role", "content_bucket", "evidence_status", "story_position",
            "candidate_type", "snapshot",
        ])
        writer.writeheader()
        writer.writerow({
            "visual_intent_id": "intent-csv", "asset_candidate_id": "asset-csv",
            "video_id": "video-csv", "scene_id": "scene-csv", "action": "replaced",
            "human_rating": "1", "wrong_era": "true", "provider": "pexels",
            "visual_role": "detail", "content_bucket": "history",
            "evidence_status": "CONTEXT_ONLY", "story_position": "hook",
            "candidate_type": "video", "snapshot": json.dumps(snapshot().model_dump(mode="json")),
        })
    imported_csv = learning.import_csv(csv_path)
    assert imported_csv[0].source == "csv_import"
    assert imported_csv[0].action == AssetDecisionAction.REPLACED
    assert imported_csv[0].flags.wrong_era is True


def test_benchmark_review_import_uses_mapping_and_does_not_invent_unrated_results(tmp_path):
    review_path = tmp_path / "blind.csv"
    with review_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=[
            "intent_id", "category", "candidate_id", "relevance_rating", "wrong_entity",
            "wrong_action", "wrong_era", "generic_visual", "near_duplicate",
            "rights_problem", "misleading_evidence",
        ])
        writer.writeheader()
        writer.writerow({"intent_id": "intent-1", "category": "history", "candidate_id": "candidate-a", "relevance_rating": "2", "wrong_era": "true"})
        writer.writerow({"intent_id": "intent-2", "category": "science", "candidate_id": "candidate-b", "relevance_rating": ""})
    metadata_path = tmp_path / "blind.metadata.json"
    metadata_path.write_text(json.dumps({
        "ranking_config_version": "benchmark-rank-v2",
        "resolver_mapping": [
            {"candidate_id": "candidate-a", "resolver": "v2", "provider": "loc", "provider_asset_id": "loc-1", "scores": {"selected": True, "lexical_score": .7, "final_score": .8}},
            {"candidate_id": "candidate-b", "resolver": "v2", "provider": "nasa", "provider_asset_id": "nasa-1", "scores": {"selected": True}},
        ],
    }), encoding="utf-8")
    imported = service().import_benchmark_review(review_path, metadata_path)
    assert len(imported) == 1
    assert imported[0].provider == "loc"
    assert imported[0].human_rating == 2
    assert imported[0].flags.wrong_era is True
    assert imported[0].snapshot.ranking_config_version == "benchmark-rank-v2"


def test_candidate_snapshot_is_internal_and_renderer_contract_unchanged():
    item = NormalizedAssetCandidate(
        provider="loc", provider_asset_id="loc-1", source_url="https://loc/item",
        preview_url="https://loc/preview", download_url="https://loc/video.mp4",
        creator="creator", width=1920, height=1080, duration_sec=6,
        license_id="Public Domain", lexical_score=.7, visual_similarity=.8,
        quality_score=.9, final_score=.85,
    )
    item.decision_trace["global_sequence"] = {"ranking_config_version": "rank-sequence-v2"}
    captured = snapshot_from_candidate(item, {"embedding_model_id": "clip", "embedding_model_revision": "rev"})
    assert captured.embedding_score == .8
    assert captured.ranking_config_version == "rank-sequence-v2"
    renderer = to_legacy_candidate(item).model_dump(mode="json")
    assert "ranking_config_version" not in renderer
    assert "human_rating" not in renderer
    assert "secondary_analytics" not in renderer


def test_asset_feedback_recording_is_opt_in_for_existing_channels():
    from production.channel_profile import channel_profile_registry

    assert channel_profile_registry.get_profile("goc_chiem_nghiem_yuubin").asset_feedback_enabled is False
    assert channel_profile_registry.get_profile("asinmochii_boni").asset_feedback_enabled is False
