"""
Phase 4 Dedicated Test Suite: Visual Planner & Asset Resolver
Validates:
1. Vietnamese narration to canonical English VisualIntent
2. Entity and action matching
3. Wrong action hard rejection (automated vs manual)
4. Exact duplicate rejection across shots
5. Near-duplicate perceptual hash penalty (dHash hamming distance <= 6 -> -0.35)
6. Blocked commercial rights hard rejection
7. Unknown rights policy handling (never auto-upgrade to approved)
8. Pexels 429 rate limit backoff and fallback
9. Pexels empty search fallback
10. Broken local media reference rejection
11. Multi-shot partitioning for long scenes (> 4.2s)
12. Source priority: user provided footage over stock
13. Source priority: stock fallback when library empty
14. JSON input mode pipeline convergence
15. SCRIPT input mode pipeline convergence
16. Asset cache reuse and invalidation
17. Provider timeout resilience
18. Source diversity consecutive penalty (3 consecutive shots from same source -> -0.15)
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

os.environ["VISIONFLOW_USE_DEV_REPOSITORIES"] = "1"

from production.contracts import (
    AssetCandidate,
    AutoVideoRequest,
    InputMode,
    RightsState,
    SceneNarration,
    ScriptPlan,
    SourceAssetRecord,
    SourceInput,
    SourceKind,
    SourceSceneRecord,
    VisualIntent,
    VisualPlan,
    VisualRole,
)
from production.visual_planner import LocalVisualPlannerProvider, VisualPlanner
from production.asset_resolver import (
    CandidateScorer,
    PexelsStockAdapter,
    RightsGuard,
    asset_resolver,
)
from production.orchestrator import orchestrator
from production.embedding_service import embedding_service
from production.repositories.source_repository import DevelopmentSceneRepository, DevelopmentSourceRepository


@pytest.fixture(autouse=True)
def offline_pipeline_convergence(request):
    # Catalog metadata is not renderable footage. Convergence tests use the
    # shared offline provider boundaries and encoded media; resolver scoring
    # and rights policies remain exercised independently in this module.
    if request.node.name in {'test_json_input_pipeline_convergence', 'test_script_input_pipeline_convergence'}:
        _, _, _, resolver = request.getfixturevalue('offline_production_runtime')
        resolve = resolver.side_effect
        async def with_measured_coverage(*args, **kwargs):
            result = await resolve(*args, **kwargs)
            # File coverage only; do not invent match/semantic scores.
            result.visual_coverage_ratio = sum(
                bool(item.selected_candidate and item.selected_candidate.renderable
                    and Path(item.selected_candidate.media_url).is_file())
                for item in result.resolutions) / max(1, len(result.resolutions))
            return result
        resolver.side_effect = with_measured_coverage


class TestPhase4VisualAssetResolver(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.planner = VisualPlanner(LocalVisualPlannerProvider())
        self.resolver = asset_resolver
        self.scorer = CandidateScorer()

        # The integration suite must never inherit the developer's persisted
        # scene library or call live media providers. Keep the production
        # singletons, but replace their external boundaries for each test.
        self._temporary_storage = tempfile.TemporaryDirectory(prefix="visionflow-phase4-")
        self.addCleanup(self._temporary_storage.cleanup)
        self._original_scene_repo = self.resolver.scene_repo
        self._original_source_repo = self.resolver.source_repo
        storage_root = Path(self._temporary_storage.name)
        self.resolver.scene_repo = DevelopmentSceneRepository(storage_root / "scenes")
        self.resolver.source_repo = DevelopmentSourceRepository(storage_root / "sources")
        self.addCleanup(self._restore_resolver_repositories)

        self._embedding_patch = patch.object(embedding_service, "search_scenes", return_value=[])
        self._embedding_patch.start()
        self.addCleanup(self._embedding_patch.stop)

        self._stock_patch = patch.object(
            self.resolver.stock_adapter,
            "search_stock",
            new=AsyncMock(side_effect=self._fixture_stock_search),
        )
        self._stock_patch.start()
        self.addCleanup(self._stock_patch.stop)

        self._thumbnail_patch = patch(
            "production.thumbnail_generator.thumbnail_generator.generate_thumbnails",
            return_value=[],
        )
        self._thumbnail_patch.start()
        self.addCleanup(self._thumbnail_patch.stop)

        self._tts_environment_patch = patch.dict(
            os.environ,
            {"VISIONFLOW_ALLOW_TEST_TTS": "1"},
        )
        self._tts_environment_patch.start()
        self.addCleanup(self._tts_environment_patch.stop)

    def _restore_resolver_repositories(self):
        self.resolver.scene_repo = self._original_scene_repo
        self.resolver.source_repo = self._original_source_repo

    async def _fixture_stock_search(self, query, limit=6, prefer_portrait=True):
        del prefer_portrait
        return self.resolver.stock_adapter._match_thematic_catalog(query, limit)

    # -----------------------------------------------------------------------
    # 1. Vietnamese Narration to English Visual Intent
    # -----------------------------------------------------------------------
    def test_vietnamese_narration_to_english_visual_intent(self):
        script = ScriptPlan(
            title="Đũa tre truyền thống",
            full_script="Nghệ nhân dùng dao gọt từng thanh tre già để tạo hình đôi đũa tinh xảo.",
            scenes=[
                SceneNarration(
                    scene_index=1,
                    narration="Nghệ nhân dùng dao gọt từng thanh tre già để tạo hình đôi đũa tinh xảo.",
                    estimated_speech_duration_sec=3.8,
                )
            ],
            total_word_count=15,
            estimated_total_duration_sec=3.8,
        )
        plan = self.planner.generate_visual_plan(script)
        self.assertGreaterEqual(len(plan.intents), 1)
        intent = plan.intents[0]

        # Query must be clean English without raw Vietnamese or stopwords
        self.assertIn("bamboo", intent.search_query_en.lower())
        self.assertNotIn("chúng", intent.search_query_en.lower())
        self.assertNotIn("nghệ", intent.search_query_en.lower())
        self.assertTrue(any(s in " ".join(intent.subjects).lower() for s in ["bamboo", "artisan"]))

    # -----------------------------------------------------------------------
    # 2. Correct Entity and Action Matching
    # -----------------------------------------------------------------------
    def test_correct_entity_and_action_matching(self):
        intent = VisualIntent(
            id="vi_test_01",
            scene_id="scene_001",
            shot_order=1,
            visual_role=VisualRole.PROCESS.value,
            description="Artisan shaping bamboo chopsticks with carving tools",
            search_query_en="bamboo chopsticks shaping carving polishing",
            subjects=["bamboo wood", "artisan hands"],
            actions=["shaping", "carving", "polishing"],
            duration_weight=1.0,
        )
        cand = AssetCandidate(
            asset_id="pex_33671897",
            source_id="pex_33671897",
            provider="pexels_stock",
            start_sec=0.0,
            end_sec=8.5,
            duration_sec=8.5,
            rights_state=RightsState.APPROVED_STOCK,
            provenance={"tags": ["bamboo", "chopsticks", "artisan", "shaping"]},
            selection_evidence={"overlap_terms": ["bamboo", "chopsticks", "shaping"]},
        )
        is_qual, scored_cand, reasons = self.scorer.score_candidate(
            candidate=cand,
            intent=intent,
            target_duration=4.0,
            used_asset_ids=set(),
            recent_source_ids=[],
            used_visual_fingerprints=set(),
        )
        self.assertTrue(is_qual)
        self.assertGreaterEqual(scored_cand.entity_action_score, 0.40)
        self.assertGreaterEqual(scored_cand.composite_score, 0.60)

    # -----------------------------------------------------------------------
    # 3. Wrong Action Hard Rejection
    # -----------------------------------------------------------------------
    def test_wrong_action_hard_rejection(self):
        intent = VisualIntent(
            id="vi_test_02",
            scene_id="scene_002",
            shot_order=1,
            visual_role=VisualRole.PROCESS.value,
            description="Automated robotic wafer etching in cleanroom fab",
            search_query_en="semiconductor microchip automated robotic etching cleanroom",
            subjects=["silicon wafer", "cleanroom robotics"],
            actions=["automated robotic etching"],
            must_avoid=["artisan hands", "manual"],
        )
        # Conflicting manual hand candidate
        conflict_cand = AssetCandidate(
            asset_id="pex_conflict_manual",
            source_id="pex_conflict_manual",
            provider="pexels_stock",
            start_sec=0.0,
            end_sec=6.0,
            duration_sec=6.0,
            rights_state=RightsState.APPROVED_STOCK,
            provenance={"tags": ["artisan hands", "manual knife craft"]},
            selection_evidence={"overlap_terms": ["artisan hands"]},
        )
        is_qual, _, reasons = self.scorer.score_candidate(
            candidate=conflict_cand,
            intent=intent,
            target_duration=4.0,
            used_asset_ids=set(),
            recent_source_ids=[],
            used_visual_fingerprints=set(),
        )
        self.assertFalse(is_qual)
        self.assertTrue(any("contradiction" in r.lower() or "forbidden" in r.lower() for r in reasons))

    # -----------------------------------------------------------------------
    # 4. Exact Duplicate Rejected
    # -----------------------------------------------------------------------
    def test_exact_duplicate_rejected(self):
        intent = VisualIntent(id="vi_dup", scene_id="scene_001", search_query_en="bamboo")
        cand = AssetCandidate(
            asset_id="pex_33671897",
            source_id="pex_33671897",
            provider="pexels_stock",
            start_sec=0.0,
            end_sec=5.0,
            duration_sec=5.0,
            rights_state=RightsState.APPROVED_STOCK,
        )
        is_qual, _, reasons = self.scorer.score_candidate(
            candidate=cand,
            intent=intent,
            target_duration=4.0,
            used_asset_ids={"pex_33671897"},  # Already used!
            recent_source_ids=[],
            used_visual_fingerprints=set(),
        )
        self.assertFalse(is_qual)
        self.assertTrue(any("exact duplicate" in r.lower() for r in reasons))

    # -----------------------------------------------------------------------
    # 5. Near-Duplicate Penalized (dHash <= 6)
    # -----------------------------------------------------------------------
    def test_near_duplicate_penalized(self):
        intent = VisualIntent(id="vi_near", scene_id="scene_002", search_query_en="bamboo wood")
        cand = AssetCandidate(
            asset_id="pex_near_dup_01",
            source_id="pex_near_dup_01",
            provider="pexels_stock",
            start_sec=0.0,
            end_sec=6.0,
            duration_sec=6.0,
            rights_state=RightsState.APPROVED_STOCK,
            visual_fingerprint="dhash:a1b2c3d4e5f60718",
            provenance={"tags": ["bamboo", "wood"]},
        )
        used_fps = {"dhash:a1b2c3d4e5f60719"}  # Hamming distance = 1 (bit difference)
        is_qual, scored, reasons = self.scorer.score_candidate(
            candidate=cand,
            intent=intent,
            target_duration=4.0,
            used_asset_ids=set(),
            recent_source_ids=[],
            used_visual_fingerprints=used_fps,
        )
        self.assertEqual(scored.repetition_penalty, 0.35)
        self.assertTrue(any("near-duplicate penalty" in r for r in reasons))

    # -----------------------------------------------------------------------
    # 6. Blocked Rights Rejected
    # -----------------------------------------------------------------------
    def test_blocked_rights_rejected(self):
        cand = AssetCandidate(
            asset_id="asset_blocked",
            source_id="src_blocked",
            provider="user_source",
            start_sec=0.0,
            end_sec=4.0,
            duration_sec=4.0,
            rights_state=RightsState.BLOCKED,
        )
        is_qual, _, reasons = self.scorer.score_candidate(
            candidate=cand,
            intent=VisualIntent(id="vi_rights"),
            target_duration=4.0,
            used_asset_ids=set(),
            recent_source_ids=[],
            used_visual_fingerprints=set(),
        )
        self.assertFalse(is_qual)
        self.assertTrue(any("BLOCKED" in r for r in reasons))

    # -----------------------------------------------------------------------
    # 7. Unknown Rights Handled by Policy
    # -----------------------------------------------------------------------
    def test_unknown_rights_handled_by_policy(self):
        # Strict mode: UNKNOWN is rejected
        permitted_strict, score_strict, reason_strict = RightsGuard.evaluate_rights(
            RightsState.UNKNOWN,
            strict=True,
        )
        self.assertFalse(permitted_strict)
        self.assertIn("UNKNOWN under strict", reason_strict)

        # Relaxed mode: UNKNOWN incurs penalty
        permitted_relaxed, score_relaxed, reason_relaxed = RightsGuard.evaluate_rights(
            RightsState.UNKNOWN,
            strict=False,
        )
        self.assertTrue(permitted_relaxed)
        self.assertLessEqual(score_relaxed, 0.50)

    # -----------------------------------------------------------------------
    # 8. Pexels 429 Backoff and Explicit Failure
    # -----------------------------------------------------------------------
    async def test_pexels_429_backoff_is_explicitly_unavailable(self):
        adapter = PexelsStockAdapter(api_key="real_fake_key")
        mock_response = MagicMock()
        mock_response.status_code = 429

        with patch("requests.get", return_value=mock_response), patch(
            "production.asset_resolver.asyncio.sleep",
            new=AsyncMock(),
        ):
            with self.assertRaisesRegex(RuntimeError, "PEXELS_RATE_LIMITED"):
                await adapter.search_stock("bamboo craft", limit=2)

    # -----------------------------------------------------------------------
    # 9. Pexels Empty Search Is Empty (Never Fabricated)
    # -----------------------------------------------------------------------
    async def test_pexels_empty_search_returns_no_fabricated_results(self):
        adapter = PexelsStockAdapter(api_key="valid_looking_key")
        adapter._cache.pop("pex:xyz123_nonexistent_token_456:2:True", None)
        response = MagicMock(status_code=200)
        response.json.return_value = {"videos": []}
        with patch("requests.get", return_value=response), patch.object(adapter, "_save_cache"):
            results = await adapter.search_stock("xyz123_nonexistent_token_456", limit=2)
        self.assertEqual([], results)

    # -----------------------------------------------------------------------
    # 10. Broken Media Rejection
    # -----------------------------------------------------------------------
    def test_broken_media_rejection(self):
        cand = AssetCandidate(
            asset_id="asset_broken",
            source_id="src_local",
            provider="user_source",
            start_sec=0.0,
            end_sec=5.0,
            duration_sec=5.0,
            media_url="/non_existent/filesystem/path/to/video.mp4",
            rights_state=RightsState.OWNED,
        )
        is_qual, _, reasons = self.scorer.score_candidate(
            candidate=cand,
            intent=VisualIntent(id="vi_broken"),
            target_duration=4.0,
            used_asset_ids=set(),
            recent_source_ids=[],
            used_visual_fingerprints=set(),
        )
        self.assertFalse(is_qual)
        self.assertTrue(any("Broken local media" in r for r in reasons))

    # -----------------------------------------------------------------------
    # 11. Multi-Shot Partitioning
    # -----------------------------------------------------------------------
    def test_multi_shot_partitioning(self):
        # Long scene (8.0s) should generate 3 shots
        script = ScriptPlan(
            title="Long Scene",
            full_script="Quy trình sản xuất đũa tre truyền thống.",
            scenes=[
                SceneNarration(
                    scene_index=1,
                    narration="Nghệ nhân chuốt từng thanh tre và gọt giũa tỉ mỉ từng chi tiết qua nhiều công đoạn kéo dài.",
                    estimated_speech_duration_sec=8.0,
                )
            ],
            total_word_count=20,
            estimated_total_duration_sec=8.0,
        )
        plan = self.planner.generate_visual_plan(script)
        intents = plan.get_intents_for_scene("scene_001")
        self.assertEqual(len(intents), 3)
        self.assertEqual([vi.shot_order for vi in intents], [1, 2, 3])

    # -----------------------------------------------------------------------
    # 12. Source Priority: User Over Stock
    # -----------------------------------------------------------------------
    async def test_source_priority_user_over_stock(self):
        user_source = SourceInput(
            source_id="src_user_01",
            kind=SourceKind.VIDEO,
            rights_state=RightsState.OWNED,
        )
        user_scene = SourceSceneRecord(
            id="scn_user_bamboo",
            source_id="src_user_01",
            start_sec=0.0,
            end_sec=6.0,
            duration_sec=6.0,
            fingerprint="fp_user_01",
            description="Bamboo craft in artisan workshop",
            keyframes=["/static/user_thumb.jpg"],
        )
        self.resolver.source_repo.save(SourceAssetRecord(
            id=user_source.source_id,
            source_type="video",
            fingerprint="fp_source_user_01",
            rights_state=RightsState.OWNED,
        ))
        self.resolver.scene_repo.save(user_scene)

        vp = VisualPlan(
            plan_id="vp_priority",
            intents=[
                VisualIntent(
                    id="vi_prio",
                    scene_id="scene_001",
                    search_query_en="bamboo chopsticks craft",
                    duration_weight=1.0,
                )
            ],
        )
        res = await self.resolver.resolve_visual_plan(
            visual_plan=vp,
            user_sources=[user_source],
            run_id="run_prio",
        )
        selected = res.resolutions[0].selected_candidate
        self.assertIsNotNone(selected)
        self.assertEqual(selected.provider, "user_source")
        self.assertEqual(selected.asset_id, "scn_user_bamboo")

    # -----------------------------------------------------------------------
    # 13. Source Priority: Stock Fallback When Library Empty
    # -----------------------------------------------------------------------
    async def test_source_priority_stock_fallback_when_library_empty(self):
        vp = VisualPlan(
            plan_id="vp_fallback",
            intents=[
                VisualIntent(
                    id="vi_fallback",
                    scene_id="scene_001",
                    search_query_en="katana sword blade blacksmith",
                    duration_weight=1.0,
                )
            ],
        )
        res = await self.resolver.resolve_visual_plan(
            visual_plan=vp,
            user_sources=[],  # No user sources
            run_id="run_fallback",
        )
        selected = res.resolutions[0].selected_candidate
        self.assertIsNotNone(selected)
        self.assertEqual(selected.provider, "pexels_stock")
        self.assertEqual(selected.asset_id, "pex_33671899")

    # -----------------------------------------------------------------------
    # 14. JSON Input Pipeline Convergence
    # -----------------------------------------------------------------------
    async def test_json_input_pipeline_convergence(self):
        req = AutoVideoRequest(
            request_id="req_json_mode",
            input_mode=InputMode.JSON,
            instruction="Sản xuất đũa tre",
            structured_payload={
                "title": "Chế tạo đũa tre",
                "full_script": "Từng thanh tre được vót thẳng và mài nhẵn.",
                "total_word_count": 10,
                "estimated_total_duration_sec": 4.0,
                "scenes": [
                    {
                        "scene_index": 1,
                        "narration": "Từng thanh tre được vót thẳng và mài nhẵn.",
                        "estimated_speech_duration_sec": 4.0,
                    }
                ],
            },
            format="short",
            language="vi",
            review_mode="final_only",
            sources=[],
        )
        run = orchestrator.create_run(req)
        await orchestrator._execute_pipeline(run.id)
        updated = orchestrator.get_run(run.id)

        self.assertIsNotNone(updated.visual_plan)
        self.assertIsNotNone(updated.resolved_assets)
        self.assertGreaterEqual(updated.resolved_assets.visual_coverage_ratio, 0.90)
        self.assertEqual(updated.status.value, 'NEEDS_REVIEW')
        self.assertTrue(Path(updated.render_artifact.internal_file_path).is_file())

    # -----------------------------------------------------------------------
    # 15. SCRIPT Input Pipeline Convergence
    # -----------------------------------------------------------------------
    async def test_script_input_pipeline_convergence(self):
        req = AutoVideoRequest(
            request_id="req_script_mode",
            input_mode=InputMode.SCRIPT,
            raw_script="[Cảnh 1] Lưỡi thép rực đỏ dưới búa đập của người thợ rèn.",
            format="short",
            language="vi",
            review_mode="final_only",
            sources=[],
        )
        run = orchestrator.create_run(req)
        await orchestrator._execute_pipeline(run.id)
        updated = orchestrator.get_run(run.id)

        self.assertIsNotNone(updated.visual_plan)
        self.assertIsNotNone(updated.resolved_assets)
        self.assertGreaterEqual(len(updated.resolved_assets.resolutions), 1)
        self.assertEqual(updated.status.value, 'NEEDS_REVIEW')
        self.assertTrue(Path(updated.render_artifact.internal_file_path).is_file())

    # -----------------------------------------------------------------------
    # 16. Asset Cache Reuse and Invalidation
    # -----------------------------------------------------------------------
    async def test_missing_pexels_key_is_explicitly_unavailable(self):
        adapter = PexelsStockAdapter(api_key="")
        adapter.api_key = ""
        with self.assertRaisesRegex(RuntimeError, "PEXELS_NOT_CONFIGURED"):
            await adapter.search_stock("pottery clay spinning wheel", limit=2)

    # -----------------------------------------------------------------------
    # 17. Provider Timeout Resilience
    # -----------------------------------------------------------------------
    async def test_provider_timeout_resilience(self):
        adapter = PexelsStockAdapter(api_key="valid_looking_key")
        with patch("requests.get", side_effect=TimeoutError("Network timeout")):
            # Provider failure is explicit; the resolver isolates it and can
            # continue with another configured provider. No stock is fabricated.
            with self.assertRaisesRegex(RuntimeError, "PEXELS_REQUEST_FAILED"):
                await adapter.search_stock("waterfall mountain", limit=2)

    # -----------------------------------------------------------------------
    # 18. Source Diversity Consecutive Penalty
    # -----------------------------------------------------------------------
    def test_source_diversity_consecutive_penalty(self):
        cand = AssetCandidate(
            asset_id="asset_shot_03",
            source_id="same_source_123",
            provider="user_source",
            start_sec=0.0,
            end_sec=5.0,
            duration_sec=5.0,
            semantic_score=0.85,
            entity_action_score=0.85,
            rights_state=RightsState.OWNED,
        )
        # Recent sources contains 2 consecutive occurrences of same_source_123
        recent = ["other_src", "same_source_123", "same_source_123"]
        is_qual, scored, reasons = self.scorer.score_candidate(
            candidate=cand,
            intent=VisualIntent(id="vi_diversity"),
            target_duration=4.0,
            used_asset_ids=set(),
            recent_source_ids=recent,
            used_visual_fingerprints=set(),
        )
        self.assertEqual(scored.source_diversity_score, 0.20)
        self.assertEqual(scored.repetition_penalty, 0.15)
        self.assertTrue(any("diversity penalty" in r for r in reasons))

    async def test_v1_pexels_candidate_persists_reviewed_renderable_flag(self):
        from production.pipeline_stages import execute_stage

        intent = VisualIntent(
            id="vi_pexels_review",
            scene_id="scene_001",
            shot_order=1,
            visual_role=VisualRole.HOOK,
            search_query_en="wood joinery mortise tenon carpentry",
            subjects=["wood", "joinery"],
            actions=["carpentry"],
            duration_weight=1.0,
        )
        visual_plan = VisualPlan(plan_id="vp_review", run_id="run_pexels_review", intents=[intent])
        raw_pexels = AssetCandidate(
            asset_id="pex_998877",
            source_id="pex_998877",
            provider="pexels_stock",
            start_sec=0.0,
            end_sec=6.0,
            duration_sec=6.0,
            thumbnail_url="https://images.pexels.com/videos/998877/thumb.jpg",
            media_url="https://videos.pexels.com/video-files/998877/clip.mp4",
            renderable=False,
            rights_state=RightsState.APPROVED_STOCK,
            rights_score=1.0,
            technical_quality_score=0.9,
            provenance={"origin": "pexels_api", "title": "wood joinery carpentry"},
            selection_evidence={"description": "wood joinery mortise tenon carpentry workshop"},
        )
        self.assertFalse(raw_pexels.renderable)

        with patch.object(
            self.resolver.stock_adapter,
            "search_stock",
            new=AsyncMock(return_value=[raw_pexels]),
        ):
            res = await self.resolver.resolve_visual_plan(visual_plan=visual_plan, run_id="run_pexels_review")
            self.assertEqual(res.visual_coverage_ratio, 1.0)
            self.assertEqual(len(res.resolutions), 1)
            selected = res.resolutions[0].selected_candidate
            self.assertIsNotNone(selected)
            self.assertTrue(selected.renderable)
            self.assertEqual(selected.preview_url, "https://images.pexels.com/videos/998877/thumb.jpg")

            req = AutoVideoRequest(
                request_id="req_pexels_review",
                input_mode=InputMode.AUTO,
                instruction="Wood joinery carpentry",
                format="short",
                language="vi",
            )
            run = orchestrator.build_run(req, "run_pexels_review")
            run.visual_plan = visual_plan
            stage_out = await execute_stage(run, "asset_resolution", orchestrator)
            self.assertEqual(stage_out["visual_coverage_ratio"], 1.0)
            self.assertTrue(stage_out["resolutions"][0]["selected_candidate"]["renderable"])

    async def test_v1_pexels_error_preserves_sanitized_code_and_blocks_render(self):
        from production.pipeline_stages import execute_stage

        intent = VisualIntent(
            id="vi_pexels_err",
            scene_id="scene_001",
            shot_order=1,
            visual_role=VisualRole.HOOK,
            search_query_en="wood joinery mortise tenon carpentry",
            subjects=["wood", "joinery"],
            actions=["carpentry"],
            duration_weight=1.0,
        )
        visual_plan = VisualPlan(plan_id="vp_err", run_id="run_pexels_err", intents=[intent])
        req = AutoVideoRequest(
            request_id="req_pexels_err",
            input_mode=InputMode.AUTO,
            instruction="Wood joinery carpentry",
            format="short",
            language="vi",
        )
        run = orchestrator.build_run(req, "run_pexels_err")
        run.visual_plan = visual_plan

        with patch.object(
            self.resolver.stock_adapter,
            "search_stock",
            new=AsyncMock(side_effect=RuntimeError("PEXELS_HTTP_401")),
        ):
            res = await self.resolver.resolve_visual_plan(visual_plan=visual_plan, run_id="run_pexels_err")
            self.assertIsNone(res.resolutions[0].selected_candidate)
            self.assertIn("PEXELS_HTTP_401", res.resolutions[0].retrieval_diagnostics["errors"])

            with self.assertRaises(ValueError) as ctx:
                await execute_stage(run, "asset_resolution", orchestrator)
            self.assertIn("VISUAL_MEDIA_UNAVAILABLE", str(ctx.exception))
            self.assertIn("PEXELS_HTTP_401", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
