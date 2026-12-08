"""Regression cases: absent verification must not become a successful QC gate."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from production.contracts import (
    AssetResolutionResult, AutoVideoRequest, EditorPlan, FactPack, ProductionRun, ProductionRunStatus,
    QualityAxisReport, QualityStatus, RenderArtifact, SceneNarration, ScriptPlan,
    StoryPlan,
)
from production.research_service import (
    DeepResearchProvider, GeminiResearchProvider, WebGroundedResearchProvider,
)
from production.quality.frame_semantic_qc import FrameSemanticQCEngine
from production.quality.semantic_qc import SemanticQCEvaluator
from production.quality_orchestrator import QualityOrchestrator


@pytest.mark.parametrize("repeated", ["CÁCH BÁNH RĂNG QUAY!", "Khám phá cách bánh răng quay"])
def test_scheduled_idea_rejects_a_repeated_selection_before_script(monkeypatch, repeated):
    from production import orchestrator as module
    from production.pipeline_stages import execute_stage

    facts = FactPack(topic="Fixture", suggested_angles=["Cách bánh răng quay", "Vì sao trục dẫn đổi tốc độ"])
    research = Mock(return_value=facts)
    story = Mock(return_value=SimpleNamespace(angle=repeated))
    monkeypatch.setattr(module.research_agent, "generate_fact_pack", research)
    monkeypatch.setattr(module.story_planner, "generate_story_plan", story)
    run = ProductionRun(id="scheduled", request=AutoVideoRequest(request_id="scheduled", instruction="Fixture", overrides={
        "editorial_schedule": {"version": 1}, "recent_scheduled_angles": ["Cách  bánh răng quay."],
    }))
    with pytest.raises(ValueError, match="SCHEDULED_IDEA_ALREADY_USED"):
        asyncio.run(execute_stage(run, "research_story", module.orchestrator))
    assert research.call_args.kwargs["instruction"] == "Fixture"
    assert story.call_args.kwargs["fact_pack"].suggested_angles == ["Vì sao trục dẫn đổi tốc độ"]
    assert len(facts.suggested_angles) == 2


@pytest.mark.parametrize(("prior", "selected"), [
    ("Cách bánh răng quay", "Vì sao bánh răng quay ngược chiều"),
    ("Cách bánh răng quay", "Cách bánh răng quay khi tải nặng"),
    ("Cách bánh răng quay", "Cách bánh răng không quay"),
    ("How a thermostat works", "Why a thermostat stops working"),
])
def test_scheduled_idea_keeps_different_questions_on_the_same_subject(monkeypatch, prior, selected):
    from production import orchestrator as module
    from production.pipeline_stages import execute_stage

    facts = FactPack(topic="Fixture", suggested_angles=[prior, selected])
    monkeypatch.setattr(module.research_agent, "generate_fact_pack", lambda **_: facts)
    story = Mock(return_value=StoryPlan(angle=selected, audience_promise="Fixture", hook_mechanism="Fixture"))
    monkeypatch.setattr(module.story_planner, "generate_story_plan", story)
    run = ProductionRun(id="scheduled", request=AutoVideoRequest(request_id="scheduled", instruction="Fixture", overrides={
        "editorial_schedule": {"version": 1}, "recent_scheduled_angles": [prior],
    }))
    output = asyncio.run(execute_stage(run, "research_story", module.orchestrator))
    assert output["idea_selection"]["selected_angle"] == selected
    assert story.call_args.kwargs["fact_pack"].suggested_angles == [selected]
    assert not output["idea_selection"]["external_verification_performed"]


def test_render_narration_uses_verified_artifact_and_offline_recognizer(tmp_path, monkeypatch):
    import hashlib
    from production.quality import narration_alignment as alignment

    model = tmp_path / "asr"
    model.mkdir()
    for filename in ("model.bin", "tokenizer.json"):
        (model / filename).write_bytes(b"fixture")
    monkeypatch.setenv("VISIONFLOW_LOCAL_NARRATION_MODEL", str(model))
    video = tmp_path / "final.mp4"
    video.write_bytes(b"fixture video")
    digest = hashlib.sha256(video.read_bytes()).hexdigest()
    scenes = [SimpleNamespace(scene_index=1, narration="Cơ cấu quay", timeline_start=0, timeline_end=2),
              SimpleNamespace(scene_index=2, narration="Trục dẫn", timeline_start=2, timeline_end=4),
              SimpleNamespace(scene_index=3, narration="Phần kết", timeline_start=4, timeline_end=6)]
    run = SimpleNamespace(review_revision=1, editor_plan=SimpleNamespace(scenes=scenes),
                          request=SimpleNamespace(language="vi-VN"))
    words = [{"start": 0.1, "end": 1.5, "text": "Cơ cấu quay"},
             {"start": 2.1, "end": 3.5, "text": "Trục khác"}]
    process = Mock(return_value=SimpleNamespace(stdout=json.dumps(words)))
    monkeypatch.setattr(alignment.subprocess, "run", process)
    observed = {"review_revision": 1, "artifact_sha256": digest}
    artifact = SimpleNamespace(checksum_sha256=digest, duration_seconds=6)
    result = alignment.inspect_narration(video, run, artifact, observed)
    assert result["status"] == "ADVISORY"
    assert [scene["word_error_rate"] for scene in result["scenes"]] == [0.0, 0.5, None]
    assert process.call_args.args[0][-2:] == [str(video), "vi"]
    assert process.call_args.kwargs["env"]["HF_HUB_OFFLINE"] == "1"
    assert alignment._recognizer_slot.acquire(blocking=False)
    try:
        assert alignment.inspect_narration(video, run, artifact, observed)["reason"] == "LOCAL_TRANSCRIPTION_BUSY"
    finally:
        alignment._recognizer_slot.release()
    video.write_bytes(b"changed")
    assert alignment.inspect_narration(video, run, artifact, observed)["status"] == "NOT_EVALUATED"
    process.assert_called_once()


def test_render_visual_advice_is_bound_to_frame_bytes_and_budget(tmp_path, monkeypatch):
    import hashlib
    from production.quality import render_semantic_review as review
    from production.gemini_budget import current_provider_execution
    from production.tenant_scope import production_scope

    monkeypatch.setenv("VISIONFLOW_RENDER_SEMANTIC_REVIEW", "1")
    monkeypatch.setenv("VISIONFLOW_ENABLE_LIVE_GEMINI", "1")
    monkeypatch.setattr(review, "active_gemini_key", lambda: "fixture-only")
    frame = tmp_path / "frame.png"
    Image.new("RGB", (16, 16), "red").save(frame)
    digest = hashlib.sha256(frame.read_bytes()).hexdigest()
    kinds = ("early", "mid", "late")
    report = SimpleNamespace(samples=[SimpleNamespace(scene_index=1, sample_type=k, frame_path=frame) for k in kinds])
    scene = SimpleNamespace(scene_index=1, scene_id="scene-1", narration="See why the wheel turns.")
    observations = {"scenes": [{"scene_index": 1, "frames": [{"kind": k, "sha256": digest} for k in kinds]}]}
    run = SimpleNamespace(id="fixture", organization_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", review_revision=2,
                          editor_plan=SimpleNamespace(scenes=[scene]),
                          visual_plan=SimpleNamespace(intents=[SimpleNamespace(scene_id=scene.scene_id, description="Red object")]))
    artifact = SimpleNamespace(checksum_sha256="a" * 64)
    calls = []
    story = [{"criterion": criterion, "verdict": "UNCERTAIN", "scene_index": 1,
              "excerpt": "the wheel turns", "observation": "The narrator mentions the wheel."}
             for criterion in ("OPENING", "FLOW", "PAYOFF")]

    def generate_content(**kwargs):
        calls.append(current_provider_execution())
        assert len(kwargs["contents"]) == 4
        return SimpleNamespace(text=json.dumps({"scenes": [{
            "scene_index": 1, "verdict": "MISMATCH", "sample": "mid", "observation": "Only a uniform red image appears.",
        }], "story": story}))

    client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content), close=Mock())
    monkeypatch.setattr(review, "create_gemini_client", lambda *args, **kwargs: client)
    assert review.inspect_rendered_visuals(run, artifact, observations, report)["reason"] == "ORGANIZATION_SCOPE_REQUIRED"
    with production_scope(run.organization_id, "fixture"):
        finding = review.inspect_rendered_visuals(run, artifact, observations, report)
    assert finding["status"] == "ADVISORY"
    assert finding["artifact_sha256"] == artifact.checksum_sha256
    assert finding["scenes"][0]["frame_sha256"] == digest
    assert finding["story"]["basis"] == "PLANNED_NARRATION"
    assert finding["story"]["findings"][0]["excerpt"] in scene.narration
    assert calls[0]["stage"] == "render_semantic_review" and calls[0]["logical_call_id"]
    client.close.assert_called_once()
    story[0]["excerpt"] = "This quotation was invented."
    with production_scope(run.organization_id, "fixture"):
        fabricated = review.inspect_rendered_visuals(run, artifact, observations, report)
    assert fabricated["status"] == "ADVISORY"
    assert fabricated["story"]["status"] == "NOT_EVALUATED"
    Image.new("RGB", (16, 16), "blue").save(frame)
    with production_scope(run.organization_id, "fixture"):
        assert review.inspect_rendered_visuals(run, artifact, observations, report)["reason"] == "FRAME_CHECKSUM_MISMATCH"
    assert len(calls) == 2


def test_missing_shot_match_metadata_is_unknown_not_pass_or_mismatch():
    from production.contracts import ScenePlan, ShotPlan
    plan = EditorPlan(plan_id='unknown-match', scenes=[ScenePlan(scene_id='s1', narration='Fixture', shots=[
        ShotPlan(shot_id='a', asset_id='fixture', match_score=None)])])
    axis = SemanticQCEvaluator()._evaluate_visual_axis(plan, None, None)
    assert axis.status == QualityStatus.NOT_EVALUATED and axis.score is None
    assert not axis.blockers


@pytest.mark.parametrize("provider", [WebGroundedResearchProvider, DeepResearchProvider])
def test_placeholder_research_does_not_claim_external_verification(provider):
    pack = provider().extract_fact_pack("A claim supplied by the user")
    assert not pack.external_verification_performed
    assert pack.research_mode == "SOURCE_EXTRACTION"
    assert all(e.source_kind in {"USER_PROMPT", "SOURCE_DOCUMENT"} for e in pack.evidence_items)
    assert all(e.source_ref != "web://verified_search_engine" for e in pack.evidence_items)


def test_model_cannot_self_certify_retrieval(monkeypatch):
    import production.gemini_budget as budgets
    monkeypatch.setattr(budgets, 'BudgetedGeminiClient', lambda client: client)
    from google import genai
    client = Mock()
    client.models.generate_content.return_value.text = json.dumps({
        "topic": "test", "research_mode": "WEB_SEARCH", "provider": "verified",
        "external_verification_performed": True,
        "evidence_items": [{"id": "ev_1", "snippet": "Claim", "source_kind": "WEB_SCRAPE", "source_ref": "https://invented.example"}],
    })
    monkeypatch.setattr(genai, "Client", Mock(return_value=client))
    pack = GeminiResearchProvider(api_key="test-only").extract_fact_pack("test")
    assert not pack.external_verification_performed
    assert pack.research_mode == "SOURCE_EXTRACTION"
    assert pack.evidence_items[0].source_ref == "provided_input"
    assert pack.evidence_items[0].source_kind == "USER_PROMPT"


def test_unimplemented_grounding_rejected_before_network(monkeypatch):
    from google import genai
    client = Mock()
    monkeypatch.setattr(genai, "Client", client)
    with pytest.raises(NotImplementedError):
        GeminiResearchProvider(api_key="test-only", enable_grounding=True).extract_fact_pack("test")
    client.assert_not_called()


def test_pixels_not_compressed_bytes_and_invalid_input(tmp_path):
    engine = FrameSemanticQCEngine(ffmpeg_bin="unused")
    solid = tmp_path / "solid.png"
    Image.new("RGB", (64, 64), "red").save(solid)
    assert engine.analyze_frame_variance(solid)[0]
    corrupt = tmp_path / "bad.jpg"
    corrupt.write_bytes(b"not an image" * 100)
    with pytest.raises(Exception):
        engine.analyze_frame_variance(corrupt)


@pytest.mark.parametrize("frame_count", [0, 2, 3])
def test_frame_sampling_never_implies_semantic_verification(tmp_path, monkeypatch, frame_count):
    engine = FrameSemanticQCEngine(ffmpeg_bin="unused")
    image = tmp_path / "frame.png"
    pixels = Image.new("RGB", (32, 32))
    pixels.putdata([(255, 255, 255) if (x + y) % 2 else (0, 0, 0) for y in range(32) for x in range(32)])
    pixels.save(image)
    plan = SimpleNamespace(scenes=[SimpleNamespace(scene_index=1, shots=[])])
    monkeypatch.setattr(engine, "extract_scene_keyframes", lambda *a: [(1, str(i), float(i), image) for i in range(frame_count)])
    result = engine.evaluate(tmp_path / "video.mp4", plan)
    assert result.expected_frames == 3
    assert result.is_pass == (frame_count == 3)
    assert result.semantic_status == QualityStatus.NOT_EVALUATED
    assert all(s.semantic_match is None for s in result.samples)


def test_claim_reference_structure_is_not_fact_check():
    script = ScriptPlan(title="test", full_script="Claim", scenes=[SceneNarration(scene_index=1, narration="Claim", fact_refs=["missing"])])
    evaluator = SemanticQCEvaluator()
    result = evaluator._evaluate_content_axis(script, FactPack(topic="test"))
    assert result.status == QualityStatus.FAIL
    assert any("unknown claim" in b for b in result.blockers)
    script.scenes[0].fact_refs = []
    result = evaluator._evaluate_content_axis(script, FactPack(topic="test", external_verification_performed=True))
    assert result.status == QualityStatus.NOT_EVALUATED
    assert result.score is None


@pytest.mark.parametrize("frame_error", [False, True])
def test_missing_or_failed_inspection_routes_to_review(monkeypatch, tmp_path, frame_error):
    qc = QualityOrchestrator()
    run = ProductionRun(id="truthfulness", request=AutoVideoRequest(request_id="test", instruction="test"))
    artifact = RenderArtifact(run_id=run.id, output_path_ref="test.mp4", duration_seconds=5)
    passed = lambda: QualityAxisReport(status=QualityStatus.PASS, score=1)
    monkeypatch.setattr(qc.technical_evaluator, "evaluate", lambda *a: passed())
    monkeypatch.setattr(qc.semantic_evaluator, "evaluate", lambda **kw: (passed(), passed()))
    monkeypatch.setattr(qc.editorial_evaluator, "evaluate", lambda *a: passed())
    monkeypatch.setattr(qc, "_evaluate_rights_axis", lambda r: passed())
    if frame_error:
        video = tmp_path / "video.mp4"
        video.touch()
        artifact.internal_file_path = str(video)
        # Skip model construction; the injected evaluator fails before inspecting it.
        run.editor_plan = EditorPlan(plan_id="test")
        monkeypatch.setattr(qc.frame_evaluator, "evaluate", Mock(side_effect=RuntimeError("decoder failure")))
    report = qc.run_post_render_qc(run, artifact, allow_auto_render=False)
    assert report.overall_status == QualityStatus.NOT_EVALUATED
    assert report.score is None
    assert run.status == ProductionRunStatus.NEEDS_REVIEW
    assert run.first_pass_qc_pass is False
    assert "visual" in report.details["incomplete_axes"]
    assert "All active" not in report.evaluator_disclaimer


def test_story_plan_presence_does_not_score_engagement():
    run = ProductionRun(id="story", request=AutoVideoRequest(request_id="test", instruction="test"),
                        story_plan=StoryPlan(angle="test", audience_promise="test", hook_mechanism="test"))
    result = QualityOrchestrator()._evaluate_story_axis(run)
    assert result.status == QualityStatus.NOT_EVALUATED
    assert result.score is None


def test_decode_failure_cannot_pass_frame_qc(tmp_path, monkeypatch):
    engine = FrameSemanticQCEngine(ffmpeg_bin="unused")
    image = tmp_path / "invalid.jpg"
    image.write_bytes(b"invalid encoded image")
    plan = SimpleNamespace(scenes=[SimpleNamespace(scene_index=1, shots=[])])
    monkeypatch.setattr(engine, "extract_scene_keyframes", lambda *a: [(1, str(i), i, image) for i in range(3)])
    report = engine.evaluate(tmp_path / "video.mp4", plan)
    assert not report.is_pass
    assert report.total_frames_sampled == 0
    assert any("FRAME_DECODE_FAILED" in r for r in report.rejection_reasons)


def test_complete_pixel_coverage_does_not_clear_metadata_blocker(tmp_path, monkeypatch):
    qc = QualityOrchestrator()
    video = tmp_path / "video.mp4"
    video.touch()
    run = ProductionRun(id="blocked", request=AutoVideoRequest(request_id="test", instruction="test"),
                        editor_plan=EditorPlan(plan_id="test"))
    artifact = RenderArtifact(run_id=run.id, output_path_ref="test.mp4", duration_seconds=5, internal_file_path=str(video))
    monkeypatch.setattr(qc.technical_evaluator, "evaluate", lambda *a: QualityAxisReport(status=QualityStatus.PASS))
    monkeypatch.setattr(qc.semantic_evaluator, "evaluate", lambda **kw: (
        QualityAxisReport(status=QualityStatus.FAIL, blockers=["Wrong entity in selected asset"]),
        QualityAxisReport(status=QualityStatus.NOT_EVALUATED),
    ))
    monkeypatch.setattr(qc.frame_evaluator, "evaluate", lambda *a: SimpleNamespace(
        is_pass=True, total_frames_sampled=3, expected_frames=3, semantic_status=QualityStatus.NOT_EVALUATED))
    report = qc.run_post_render_qc(run, artifact, allow_auto_render=False)
    assert report.overall_status == QualityStatus.FAIL
    assert "Wrong entity in selected asset" in report.blockers
    assert run.status != ProductionRunStatus.READY


def test_missing_assets_do_not_hide_recorded_rights_blocker():
    run = ProductionRun(id="rights", request=AutoVideoRequest(request_id="test", instruction="test"),
                        resolved_assets=AssetResolutionResult(run_id="rights", rights_blocker_count=1))
    result = QualityOrchestrator()._evaluate_rights_axis(run)
    assert result.status == QualityStatus.FAIL
    assert result.blockers


def test_editorial_assessment_preserves_technical_blockers():
    from production.contracts import QualityReport
    from production.editorial_assessment import EditorialAssessmentRequest, record_editorial_assessment

    digest = "a" * 64
    run = ProductionRun(id="fixture", request=AutoVideoRequest(request_id="test", instruction="test"),
                        status=ProductionRunStatus.NEEDS_REVIEW, review_revision=1,
                        render_artifact=RenderArtifact(run_id="fixture", output_path_ref="/test", duration_seconds=5,
                                                       checksum_sha256=digest))
    run.quality_report = QualityReport(
        report_id="initial", run_id=run.id, stage_name="final_qc", blockers=["Technical blocker"],
        axes={axis: QualityAxisReport(status=QualityStatus.NOT_EVALUATED) for axis in ("story", "visual", "content")},
        details={"render_observations": {"artifact_sha256": digest, "review_revision": 1,
                                         "scenes": [{"scene_index": 1, "frames": [{}, {}, {}]}]}},
    )
    command = EditorialAssessmentRequest(
        expected_revision=1, expected_artifact_sha256=digest, expected_quality_report_id="initial",
        story_observation="Closing shot delivers the promise.", story_delivers=True,
        factual_basis="SOURCE_REVIEWED", factual_observation="Reviewer checked the script source.",
        factual_review_complete=True,
        scenes=[{"scene_index": 1, "visual_observation": "Visual shows the spoken subject.", "visual_matches": True}],
    )
    record_editorial_assessment(run, command, "reviewer-fixture")
    assert run.quality_report.report_id != "initial"
    assert run.quality_report.overall_status == QualityStatus.FAIL
    assert run.quality_report.blockers == ["Technical blocker"]
    assert run.quality_report.details["editorial_assessment"]["reviewed_by"] == "reviewer-fixture"


def test_rights_qc_leaves_unknown_unevaluated_and_blocks_restricted():
    from production.contracts import AssetCandidate, RightsState, SceneAssetResolution

    for rights, expected in ((RightsState.UNKNOWN, QualityStatus.NOT_EVALUATED),
                             (RightsState.RESTRICTED, QualityStatus.FAIL)):
        asset = AssetCandidate(asset_id="fixture", source_id="fixture", provider="fixture", rights_state=rights)
        run = ProductionRun(id="rights", request=AutoVideoRequest(request_id="test", instruction="test"),
                            resolved_assets=AssetResolutionResult(run_id="rights", resolutions=[
                                SceneAssetResolution(scene_id="fixture", intent_id="fixture", selected_candidate=asset),
                            ]))
        result = QualityOrchestrator()._evaluate_rights_axis(run)
        assert result.status == expected
