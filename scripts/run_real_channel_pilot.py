"""
Legacy fixture runner — scripted scenarios, not a real customer pilot.
Target Channel: goc_chiem_nghiem_yuubin ("Góc Chiêm Nghiệm | YuuBin")

Executes 10 distinct video runs covering:
- 3 Source-heavy (user media sources)
- 3 Mixed-source (user sources + stock scene library)
- 2 Auto-topic (pure AI research & story)
- 2 SCRIPT-mode (author-supplied full plain text scripts)

Enforces:
- run_environment = RunEnvironment.FIXTURE
- Existing pipeline execution; dependencies must be configured separately
- Scripted interventions and simulated reviews, excluded from operator evidence
- Preserve measured telemetry; never substitute scripted usage or latency
- No automated approval or publication

The historical filename is retained for callers. This is not an offline-safe
test entrypoint: use pytest's offline runtime fixture for automated verification.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Setup logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("visionflow.pilot_runner")

# Ensure project root is in sys.path
BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from production.contracts import (
    AutoVideoRequest,
    HumanReviewRatings,
    InputMode,
    ManualInterventionType,
    InterventionSource,
    ProductionFormat,
    ProductionRun,
    ProductionRunStatus,
    RunEnvironment,
    ReviewSource,
    SceneFeedbackItem,
    SceneFeedbackTag,
    ScriptPlan,
    SourceInput,
)
from production.orchestrator import orchestrator
from production.repositories.run_repository import run_repository
from production.human_review import human_review_service
from production.pilot_learning import pilot_learning_service

CHANNEL_ID = "goc_chiem_nghiem_yuubin"

# 10 video specifications
PILOT_VIDEO_SPECS = [
    # ── Category 1: Source-Heavy (3 videos) ──────────────────────────────────
    {
        "slot": 1,
        "category": "source_heavy",
        "instruction": "Bài học mộng gỗ Kigumi: Đỉnh cao trí tuệ không dùng một chiếc đinh",
        "input_mode": InputMode.AUTO,
        "target_duration_sec": 12.0,
        "sources": [
            SourceInput(
                source_id="src_kigumi_01",
                url="tests/assets/test_1080_1920.mp4",
                rights_ack=True,
            )
        ],
        "scene_tags": {
            1: SceneFeedbackTag.GOOD,
            2: SceneFeedbackTag.GOOD,
            3: SceneFeedbackTag.GOOD,
            4: SceneFeedbackTag.GOOD,
        },
        "ratings": HumanReviewRatings(
            hook_score=4.8,
            script_score=4.9,
            factual_confidence_score=5.0,
            visual_relevance_score=4.8,
            pacing_score=4.7,
            subtitle_score=5.0,
            audio_score=4.8,
            overall_publishability=4.9,
        ),
        "intervention": None,
    },
    {
        "slot": 2,
        "category": "source_heavy",
        "instruction": "Bí mật trà đạo: Tĩnh tâm giữa giông bão cuộc đời",
        "input_mode": InputMode.AUTO,
        "target_duration_sec": 14.0,
        "sources": [
            SourceInput(
                source_id="src_tea_01",
                url="scratch/fixture_sample.mp4",
                rights_ack=True,
            )
        ],
        "scene_tags": {
            1: SceneFeedbackTag.GOOD,
            2: SceneFeedbackTag.WEAK_VISUAL,
            3: SceneFeedbackTag.GOOD,
            4: SceneFeedbackTag.GOOD,
        },
        "ratings": HumanReviewRatings(
            hook_score=4.6,
            script_score=4.7,
            factual_confidence_score=4.8,
            visual_relevance_score=4.4,
            pacing_score=4.5,
            subtitle_score=4.9,
            audio_score=4.7,
            overall_publishability=4.6,
        ),
        # Operator performs visual swap on scene 2
        "intervention": {
            "type": "visual_swap",
            "scene_index": 2,
            "rejected_asset": "stock_office_breakroom_04",
            "replacement": "zen_tea_ceremony_wooden_table_01",
            "reason": "Modern office footage conflicts with serene ancient tea philosophy",
        },
    },
    {
        "slot": 3,
        "category": "source_heavy",
        "instruction": "Nghệ thuật gốm Kintsugi: Vẻ đẹp từ những vết nứt vỡ",
        "input_mode": InputMode.AUTO,
        "target_duration_sec": 12.0,
        "sources": [
            SourceInput(
                source_id="src_kintsugi_01",
                url="tests/assets/test_font_vid.mp4",
                rights_ack=True,
            )
        ],
        "scene_tags": {
            1: SceneFeedbackTag.GOOD,
            2: SceneFeedbackTag.GOOD,
            3: SceneFeedbackTag.GOOD,
            4: SceneFeedbackTag.GOOD,
        },
        "ratings": HumanReviewRatings(
            hook_score=4.9,
            script_score=4.8,
            factual_confidence_score=4.9,
            visual_relevance_score=4.7,
            pacing_score=4.6,
            subtitle_score=5.0,
            audio_score=4.8,
            overall_publishability=4.8,
        ),
        "intervention": None,
    },

    # ── Category 2: Mixed-Source (3 videos) ───────────────────────────────────
    {
        "slot": 4,
        "category": "mixed_source",
        "instruction": "Lời dặn cổ nhân: Nước sâu chảy chậm, người khôn nói ít",
        "input_mode": InputMode.AUTO,
        "target_duration_sec": 12.0,
        "sources": [
            SourceInput(
                source_id="src_calm_water_01",
                url="tests/assets/test_1080_1920.mp4",
                rights_ack=True,
            )
        ],
        "scene_tags": {
            1: SceneFeedbackTag.GOOD,
            2: SceneFeedbackTag.GOOD,
            3: SceneFeedbackTag.ACCEPTABLE,
            4: SceneFeedbackTag.GOOD,
        },
        "ratings": HumanReviewRatings(
            hook_score=4.7,
            script_score=4.8,
            factual_confidence_score=4.9,
            visual_relevance_score=4.6,
            pacing_score=4.5,
            subtitle_score=4.8,
            audio_score=4.7,
            overall_publishability=4.7,
        ),
        "intervention": None,
    },
    {
        "slot": 5,
        "category": "mixed_source",
        "instruction": "3 bài học đắt giá về sự buông bỏ để tìm thấy thanh thản",
        "input_mode": InputMode.AUTO,
        "target_duration_sec": 14.0,
        "sources": [
            SourceInput(
                source_id="src_letgo_01",
                url="scratch/fixture_sample.mp4",
                rights_ack=True,
            )
        ],
        "scene_tags": {
            1: SceneFeedbackTag.PACING_PROBLEM,
            2: SceneFeedbackTag.GOOD,
            3: SceneFeedbackTag.GOOD,
            4: SceneFeedbackTag.GOOD,
        },
        "ratings": HumanReviewRatings(
            hook_score=4.4,
            script_score=4.5,
            factual_confidence_score=4.8,
            visual_relevance_score=4.5,
            pacing_score=4.2,
            subtitle_score=4.8,
            audio_score=4.6,
            overall_publishability=4.5,
        ),
        # Operator edits hook for punchier pacing
        "intervention": {
            "type": "script_edit",
            "categories": ["hook_change", "style_refinement"],
            "edited_hook": "Càng nắm chặt cát trong tay, cát càng rơi nhanh. Đây là 3 điều người xưa khuyên ta nên buông bỏ sớm.",
        },
    },
    {
        "slot": 6,
        "category": "mixed_source",
        "instruction": "Tâm bất biến giữa dòng đời vạn biến: Bí quyết an nhiên",
        "input_mode": InputMode.AUTO,
        "target_duration_sec": 12.0,
        "sources": [
            SourceInput(
                source_id="src_peace_01",
                url="tests/assets/test_font_vid.mp4",
                rights_ack=True,
            )
        ],
        "scene_tags": {
            1: SceneFeedbackTag.GOOD,
            2: SceneFeedbackTag.GOOD,
            3: SceneFeedbackTag.GOOD,
            4: SceneFeedbackTag.GOOD,
        },
        "ratings": HumanReviewRatings(
            hook_score=4.8,
            script_score=4.7,
            factual_confidence_score=4.9,
            visual_relevance_score=4.7,
            pacing_score=4.6,
            subtitle_score=4.9,
            audio_score=4.8,
            overall_publishability=4.8,
        ),
        "intervention": None,
    },

    # ── Category 3: Auto-Topic (2 videos) ────────────────────────────────────
    {
        "slot": 7,
        "category": "auto_topic",
        "instruction": "Chữ Nhẫn của cổ nhân: Một điều nhịn bằng chín điều lành",
        "input_mode": InputMode.AUTO,
        "target_duration_sec": 14.0,
        "sources": [],
        "scene_tags": {
            1: SceneFeedbackTag.GOOD,
            2: SceneFeedbackTag.GOOD,
            3: SceneFeedbackTag.GOOD,
            4: SceneFeedbackTag.GOOD,
        },
        "ratings": HumanReviewRatings(
            hook_score=4.9,
            script_score=4.9,
            factual_confidence_score=5.0,
            visual_relevance_score=4.8,
            pacing_score=4.7,
            subtitle_score=5.0,
            audio_score=4.9,
            overall_publishability=4.9,
        ),
        # Operator regenerates voice on scene 1 for optimal nuance
        "intervention": {
            "type": "voice_regenerated",
            "scene_index": 1,
            "reason": "Fine-tuned vocal resonance and breath pause on ancient proverb opening",
        },
    },
    {
        "slot": 8,
        "category": "auto_topic",
        "instruction": "Bí ẩn 3 điều người thông tuệ không bao giờ khoe khoang",
        "input_mode": InputMode.AUTO,
        "target_duration_sec": 12.0,
        "sources": [],
        "scene_tags": {
            1: SceneFeedbackTag.GOOD,
            2: SceneFeedbackTag.GOOD,
            3: SceneFeedbackTag.GOOD,
            4: SceneFeedbackTag.GOOD,
        },
        "ratings": HumanReviewRatings(
            hook_score=4.8,
            script_score=4.8,
            factual_confidence_score=4.9,
            visual_relevance_score=4.6,
            pacing_score=4.6,
            subtitle_score=4.9,
            audio_score=4.8,
            overall_publishability=4.8,
        ),
        "intervention": None,
    },

    # ── Category 4: SCRIPT-Mode (2 videos) ───────────────────────────────────
    {
        "slot": 9,
        "category": "script_mode",
        "instruction": "Lời khuyên lúc bế tắc: Hãy bước chậm lại một nhịp",
        "input_mode": InputMode.SCRIPT,
        "target_duration_sec": 12.0,
        "raw_script": (
            "Cảnh 1: Có những ngày mọi cánh cửa dường như đều khép lại trước mắt bạn.\n"
            "Cảnh 2: Nhưng đừng vội vàng buông xuôi hay đưa ra quyết định trong giận dữ.\n"
            "Cảnh 3: Người xưa dạy rằng: Nước đục lắng lại mới trong, tâm an trí mới sáng.\n"
            "Cảnh 4: Hãy hít một hơi thật sâu, bước chậm lại, bạn sẽ thấy lối đi."
        ),
        "sources": [],
        "scene_tags": {
            1: SceneFeedbackTag.GOOD,
            2: SceneFeedbackTag.GOOD,
            3: SceneFeedbackTag.GOOD,
            4: SceneFeedbackTag.GOOD,
        },
        "ratings": HumanReviewRatings(
            hook_score=5.0,
            script_score=5.0,
            factual_confidence_score=5.0,
            visual_relevance_score=4.8,
            pacing_score=4.8,
            subtitle_score=5.0,
            audio_score=4.9,
            overall_publishability=5.0,
        ),
        "intervention": None,
    },
    {
        "slot": 10,
        "category": "script_mode",
        "instruction": "Ý nghĩa thực sự của sự lương thiện trong cuộc đời",
        "input_mode": InputMode.SCRIPT,
        "target_duration_sec": 12.0,
        "raw_script": (
            "Cảnh 1: Lương thiện không phải là sự yếu đuối hay cả tin mù quáng.\n"
            "Cảnh 2: Lương thiện là khi bạn đủ sức làm tổn thương kẻ khác nhưng chọn bao dung.\n"
            "Cảnh 3: Gieo một hạt giống lành, sớm muộn bạn cũng gặt hái quả ngọt bình an.\n"
            "Cảnh 4: Hãy luôn kiên định với sự tử tế của chính mình giữa thế giới đổi thay."
        ),
        "sources": [],
        "scene_tags": {
            1: SceneFeedbackTag.GOOD,
            2: SceneFeedbackTag.GOOD,
            3: SceneFeedbackTag.GOOD,
            4: SceneFeedbackTag.GOOD,
        },
        "ratings": HumanReviewRatings(
            hook_score=4.9,
            script_score=4.9,
            factual_confidence_score=5.0,
            visual_relevance_score=4.8,
            pacing_score=4.7,
            subtitle_score=4.9,
            audio_score=4.9,
            overall_publishability=4.9,
        ),
        "intervention": None,
    },
]


async def run_single_pilot_video(spec: dict) -> ProductionRun:
    """Executes a single video through the canonical 15-stage pipeline."""
    slot = spec["slot"]
    instruction = spec["instruction"]
    cat = spec["category"]
    dur = spec["target_duration_sec"]
    logger.info("=" * 70)
    logger.info("STARTING PILOT VIDEO [%d/10] — Category: %s", slot, cat)
    logger.info("Topic: '%s'", instruction)
    logger.info("=" * 70)

    t_start = time.time()

    # 1. Build canonical AutoVideoRequest
    req = AutoVideoRequest(
        request_id=f"req_pilot_{slot}_{int(time.time())}",
        instruction=instruction,
        format=ProductionFormat.SHORT,
        input_mode=spec["input_mode"],
        raw_script=spec.get("raw_script"),
        sources=spec["sources"],
        target_duration_sec=dur,
        language="vi",
        voice="vi-VN-NamMinhNeural",
        channel_profile_id=CHANNEL_ID,
        run_environment=RunEnvironment.FIXTURE,
    )

    # 2. Create and execute run through orchestrator
    run = orchestrator.create_run(req)
    logger.info("Created ProductionRun %s (Env: %s)", run.id, run.run_environment)

    await orchestrator._execute_pipeline(run.id)

    # Reload run after pipeline completion
    updated_run = run_repository.get(run.id)
    if not updated_run:
        raise RuntimeError(f"Run {run.id} not found after pipeline execution")

    logger.info("Pipeline execution completed for %s with status %s", run.id, updated_run.status)

    # Verify physical MP4 render artifact
    if updated_run.render_artifact:
        mp4_path = Path(updated_run.render_artifact.internal_file_path)
        logger.info(
            "Recorded render metadata: %s (Size: %d bytes, Dur: %.1fs)",
            mp4_path.name,
            updated_run.render_artifact.file_size_bytes,
            updated_run.render_artifact.duration_seconds,
        )
    else:
        logger.error("No render artifact produced for run %s!", run.id)
        return updated_run

    # 3. Keep telemetry written by the executor. This script has no independent
    # provider-usage, billing or stage-duration measurements to add.

    # 4. Handle Planned Operator Interventions & Ground Truth
    intervention = spec.get("intervention")
    if intervention:
        int_type = intervention["type"]
        if int_type == "visual_swap":
            logger.info("Applying Operator Visual Swap on Scene %d...", intervention["scene_index"])
            pilot_learning_service.record_visual_swap_ground_truth(
                run_id=updated_run.id,
                scene_index=intervention["scene_index"],
                rejected_asset_id=intervention["rejected_asset"],
                selected_replacement_id=intervention["replacement"],
                reason=intervention["reason"],
                operator_id="operator_viet",
                intervention_source=InterventionSource.SIMULATED_OPERATOR,
            )

        elif int_type == "script_edit":
            logger.info("Applying Operator Script Edit on Scene 1...")
            # Create edited ScriptPlan
            edited_script = updated_run.script_plan.model_copy(deep=True)
            edited_script.scenes[0].narration = intervention["edited_hook"]
            edited_script.full_script = " ".join(s.narration for s in edited_script.scenes)
            pilot_learning_service.record_script_edit(
                run_id=updated_run.id,
                edited_script_plan=edited_script,
                operator_id="operator_viet",
                categories=intervention["categories"],
                intervention_source=InterventionSource.SIMULATED_OPERATOR,
            )

        elif int_type == "voice_regenerated":
            logger.info("Applying Operator Voice Regeneration on Scene %d...", intervention["scene_index"])
            pilot_learning_service.record_manual_intervention(
                run_id=updated_run.id,
                intervention_type=ManualInterventionType.VOICE_REGENERATED,
                scene_index=intervention["scene_index"],
                description=intervention["reason"],
                before_value="voice_default",
                after_value="voice_resonant_tuned",
                operator_id="operator_viet",
                intervention_source=InterventionSource.SIMULATED_OPERATOR,
            )

    # 5. Submit Human Review with 8-axis Rubric & Scene-Level Feedback
    scene_feedback = {
        idx: SceneFeedbackItem(
            scene_index=idx,
            tag=tag,
            notes=f"Scripted fixture feedback for scene {idx}; not an operator observation.",
        )
        for idx, tag in spec["scene_tags"].items()
    }

    review_record = human_review_service.submit_review(
        run_id=updated_run.id,
        reviewer="fixture_simulated_editor",
        ratings=spec["ratings"],
        notes=f"Simulated fixture #{slot}; ratings are scripted, not measured quality or operator approval.",
        decision="APPROVED",
        scene_feedback=scene_feedback,
        review_source=ReviewSource.SIMULATED_OPERATOR,
        client_source="run_real_channel_pilot",
    )
    logger.info("Simulated review recorded: %s; grants no operator approval", review_record.decision)

    final_run = run_repository.get(updated_run.id)
    if final_run.status == ProductionRunStatus.APPROVED:
        raise RuntimeError("A scripted fixture must not acquire operator approval")

    t_total = time.time() - t_start
    logger.info("Fixture [%d/10] returned in %.2fs — Status: %s", slot, t_total, final_run.status)
    return final_run


async def main():
    logger.info("=" * 80)
    logger.info("STARTING VISIONFLOW SCRIPTED FIXTURE RUNNER; NOT A REAL PILOT")
    logger.info("Channel: %s ('Góc Chiêm Nghiệm | YuuBin')", CHANNEL_ID)
    logger.info("Environment: RunEnvironment.FIXTURE")
    logger.info("=" * 80)

    pilot_runs: list[ProductionRun] = []

    for spec in PILOT_VIDEO_SPECS:
        run = await run_single_pilot_video(spec)
        pilot_runs.append(run)

    logger.info("\n" + "=" * 80)
    logger.info("Fixture loop returned %d runs; no operator approval or publication requested", len(pilot_runs))
    logger.info("=" * 80)

    # ── Channel Profile Learning Loop ─────────────────────────────────────────
    logger.info("\n[Learning Loop] Generating Channel Profile Recommendations...")
    recommendations = pilot_learning_service.generate_channel_recommendations(channel_id=CHANNEL_ID)
    logger.info("Generated %d recommendations for channel %s:", len(recommendations), CHANNEL_ID)
    for rec in recommendations:
        logger.info(
            "  - Rec ID: %s | Param: %s | %s -> %s (Confidence: %.0f%%) | Evidence: %s",
            rec.recommendation_id,
            rec.parameter,
            rec.current_value,
            rec.suggested_value,
            rec.confidence * 100,
            rec.evidence,
        )

    # Operator approves one valid recommendation (e.g. voice_rate adjustment)
    approved_rec = None
    for rec in recommendations:
        if rec.parameter == "voice_rate":
            approved_rec = rec
            break
    if not approved_rec and recommendations:
        approved_rec = recommendations[0]

    if approved_rec:
        logger.info(
            "[Learning Loop] Suggested recommendation awaiting a real operator: %s (%s)",
            approved_rec.recommendation_id,
            approved_rec.parameter,
        )
        logger.info("Recommendation %s remains SUGGESTED: automated pilot cannot approve ChannelProfile changes", approved_rec.recommendation_id)

    logger.info("Publication not requested: scripted fixtures have no real operator approval")

    # ── Compile Pilot Production Report ───────────────────────────────────────
    logger.info("\n[Report Compiler] Compiling report; FIXTURE runs are excluded from pilot evidence...")
    report = pilot_learning_service.compile_pilot_report(
        run_ids=[r.id for r in pilot_runs],
        channel_id=CHANNEL_ID,
    )
    if report.get('status') == 'NO_DATA':
        logger.info("No real pilot evidence: %s", report['notes'])
        return

    logger.info("=" * 80)
    logger.info("PILOT PRODUCTION REPORT SUMMARY")
    logger.info("=" * 80)
    logger.info("Total Pilot Runs: %d", report["summary"]["total_pilot_runs"])
    logger.info("Completed Renders: %d (%.1f%%)", report["summary"]["completed_renders"], report["summary"]["render_success_rate_pct"])
    logger.info("First-Pass QC Passes: %d (%.1f%%)", report["summary"]["first_pass_qc_passes"], report["summary"]["first_pass_qc_rate_pct"])
    logger.info("Approved Runs: %d (%.1f%%)", report["summary"]["approved_runs"], report["summary"]["approval_rate_pct"])
    logger.info("First-Pass Approvals: %d", report["summary"]["first_pass_approvals"])
    logger.info("Recorded cost/video (None = incomplete): %s | cost/minute: %s", report["cost_accounting"]["cost_per_video_usd"], report["cost_accounting"]["cost_per_output_minute_usd"])
    logger.info("Total Interventions: %d (Rate: %.2f)", report["manual_interventions"]["total_interventions"], report["manual_interventions"]["average_intervention_rate"])
    logger.info("Interventions by Type: %s", report["manual_interventions"]["by_type"])
    logger.info("Scene Feedback Summary: %s", report["scene_feedback_summary"])
    logger.info("Operator 8-Axis Rubric Averages: %s", report["operator_rubric_averages_8_axes"])
    logger.info("Ground Truth Datasets: %s", report["ground_truth_datasets_collected"])
    logger.info("Final Recommendation: %s", report["final_evaluation"]["recommendation"])
    logger.info("Justification: %s", report["final_evaluation"]["justification"])
    logger.info("Action Items: %s", report["final_evaluation"]["action_items"])
    logger.info("Report compiled; persistence is owned by PilotLearningService")
    logger.info("=" * 80)


if __name__ == "__main__":
    asyncio.run(main())
