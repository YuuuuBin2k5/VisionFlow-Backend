from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from production.contracts import VisualIntent
from production.segment_intelligence import (
    AssetPreprocessor,
    DefaultSegmentAnalyzer,
    SegmentConfig,
    SegmentDecision,
)
from production.stock_pipeline import (
    FederatedStockResolver,
    NormalizedAssetCandidate,
    StockProvider,
    to_legacy_candidate,
    write_credits_manifest,
)


def intent() -> VisualIntent:
    return VisualIntent(
        id="segment-intent", scene_id="scene-1", description="relevant artifact in the middle",
        search_query_en="relevant artifact", subjects=["artifact"], actions=["examining"],
    )


class FakeEmbedding:
    model_id = "fake"
    model_revision = "v1"
    preprocessing_version = "v1"

    def embed_text(self, text): return [1.0, 0.0]
    def embed_image(self, frame): return [1.0, 0.0] if frame == b"relevant" else [0.0, 1.0]
    def similarity(self, left, right): return sum(a * b for a, b in zip(left, right))


class ControlledAnalyzer(DefaultSegmentAnalyzer):
    def __init__(self, config, *, scene_windows=None, scene_error=False, frames=None):
        super().__init__(config)
        self.scene_windows = scene_windows
        self.scene_error = scene_error
        self.frames = frames or {}
        self.scene_called = False

    def _scene_windows(self, source_path, duration_sec):
        self.scene_called = True
        if self.scene_error:
            raise RuntimeError("detector unavailable")
        return self.scene_windows

    def _extract_frames(self, source_path, start_sec, end_sec):
        return self.frames.get(round(start_sec), [b"irrelevant"])

    @staticmethod
    def _all_black(frames):
        return False


def test_relevant_middle_segment_beats_irrelevant_beginning(tmp_path):
    analyzer = ControlledAnalyzer(
        SegmentConfig(max_segments_per_asset=3),
        scene_windows=[(0, 4), (4, 8), (8, 12)],
        frames={0: [b"irrelevant"], 4: [b"relevant"], 8: [b"irrelevant"]},
    )
    decision = analyzer.analyze(tmp_path / "video.mp4", 12, intent(), FakeEmbedding())
    assert decision.segment_start_sec == 4
    assert decision.segment_end_sec == 8
    assert decision.segment_reason == "VISUAL_EMBEDDING_MATCH"


def test_short_clip_uses_lightweight_uniform_path(tmp_path):
    analyzer = ControlledAnalyzer(
        SegmentConfig(short_clip_threshold_sec=9), frames={0: [b"relevant"]},
    )
    decision = analyzer.analyze(tmp_path / "short.mp4", 7, intent(), FakeEmbedding())
    assert analyzer.scene_called is False
    assert decision.analysis_mode == "UNIFORM_SHORT_CLIP"
    assert decision.segment_start_sec == 0
    assert decision.segment_end_sec == 6


def test_long_clip_uses_scene_detection_when_available(tmp_path):
    analyzer = ControlledAnalyzer(
        SegmentConfig(short_clip_threshold_sec=8), scene_windows=[(0, 5), (5, 10)],
        frames={0: [b"irrelevant"], 5: [b"relevant"]},
    )
    decision = analyzer.analyze(tmp_path / "long.mp4", 10, intent(), FakeEmbedding())
    assert analyzer.scene_called is True
    assert decision.analysis_mode == "SCENE_DETECTION"


def test_scene_detector_failure_falls_back_and_corrupt_window_is_skipped(tmp_path):
    analyzer = ControlledAnalyzer(
        SegmentConfig(short_clip_threshold_sec=8, segment_max_duration=5, max_segments_per_asset=3),
        scene_error=True, frames={0: [], 5: [b"relevant"], 10: [b"irrelevant"]},
    )
    decision = analyzer.analyze(tmp_path / "long.mp4", 15, intent(), FakeEmbedding())
    assert decision.analysis_mode == "UNIFORM_WINDOW_FALLBACK"
    assert decision.segment_start_sec == 5
    assert decision.segments_evaluated == 1


def test_ffmpeg_trim_output_is_probed_and_validated(tmp_path, monkeypatch):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    output = tmp_path / "prepared.mp4"
    decision = SegmentDecision(2.0, 6.0, 0.9)
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if "-show_entries" not in command:
            Path(command[-1]).write_bytes(b"prepared-video")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout=json.dumps({"format": {"duration": "4.0"}}), stderr="")

    monkeypatch.setattr("production.segment_intelligence.subprocess.run", fake_run)
    prepared = AssetPreprocessor(SegmentConfig()).prepare(source, decision, output)
    assert prepared == output
    assert output.read_bytes() == b"prepared-video"
    assert len(calls) == 2


class DownloadProvider(StockProvider):
    name = "pexels"

    async def search(self, query, limit): return []
    def normalize(self, raw): raise NotImplementedError
    async def download(self, candidate, destination, *, preview=False):
        destination.write_bytes(b"original-video")
        return destination


class FixedAnalyzer:
    def analyze(self, source_path, duration_sec, visual_intent, embedding_service=None):
        return SegmentDecision(
            3.0, 7.0, 0.95, [b"frame"], "VISUAL_EMBEDDING_MATCH", "SCENE_DETECTION", 2,
            [{"start_sec": 3.0, "end_sec": 7.0, "score": 0.95}],
        )


class FixedPreprocessor:
    def prepare(self, source_path, decision, output_path):
        output_path.write_bytes(b"prepared-segment")
        return output_path


def test_materialized_prepared_asset_reaches_renderer_and_credits_keep_source(tmp_path, monkeypatch):
    stored = {}

    class Storage:
        def put_file(self, ref, path, content_type):
            stored["ref"] = ref
            stored["bytes"] = path.read_bytes()
            stored["content_type"] = content_type
        def presigned_download(self, ref): return f"https://storage/{ref}"

    monkeypatch.setattr("production.artifact_storage.get_artifact_storage", lambda: Storage())
    candidate = NormalizedAssetCandidate(
        provider="pexels", provider_asset_id="source-1", source_url="https://pexels/source-1",
        preview_url="https://preview", download_url="https://download/source.mp4",
        creator="creator", collection="Pexels", width=1080, height=1920, duration_sec=12,
        license_id="Pexels License", license_url="https://license", attribution_text="credit",
    )
    resolver = FederatedStockResolver(
        [DownloadProvider()], segment_analyzer=FixedAnalyzer(),
        asset_preprocessor=FixedPreprocessor(), segment_intelligence_enabled=True,
    )
    storage_ref, url = asyncio.run(resolver.materialize_finalist(candidate, "run-1", "scene-1", intent()))
    assert stored["bytes"] == b"prepared-segment"
    assert stored["content_type"] == "video/mp4"
    assert candidate.local_path == storage_ref == candidate.prepared_path
    assert candidate.duration_sec == 4.0
    assert candidate.decision_trace["segment_start_sec"] == 3.0

    renderer_payload = to_legacy_candidate(candidate, url).model_dump(mode="json")
    assert renderer_payload["start_sec"] == 0.0
    assert renderer_payload["end_sec"] == 4.0
    assert "segment_reason" not in renderer_payload
    credits_path = write_credits_manifest("run-1", [("scene-1", candidate)], root=tmp_path)
    credit = json.loads(credits_path.read_text(encoding="utf-8"))["assets"][0]
    assert credit["source_url"] == "https://pexels/source-1"
    assert credit["local_path"] == storage_ref


def test_no_valid_segment_is_observable_failure(tmp_path):
    analyzer = ControlledAnalyzer(SegmentConfig(), frames={0: []})
    with pytest.raises(RuntimeError, match="NO_VALID_SEGMENT"):
        analyzer.analyze(tmp_path / "bad.mp4", 6, intent(), FakeEmbedding())
