"""Internal segment analysis and prepared-asset materialization for Phase 3."""
from __future__ import annotations

import json
import logging
import math
import os
import subprocess
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Sequence

from production.contracts import VisualIntent

logger = logging.getLogger("visionflow.production.segment_intelligence")


@dataclass(frozen=True)
class SegmentConfig:
    short_clip_threshold_sec: float = 9.0
    max_segments_per_asset: int = 6
    max_frames_per_segment: int = 3
    segment_min_duration: float = 1.5
    segment_max_duration: float = 6.0
    ffmpeg_timeout_sec: float = 60.0

    @classmethod
    def from_env(cls) -> "SegmentConfig":
        minimum = _float_env("VISIONFLOW_SEGMENT_MIN_DURATION", 1.5, 0.5, 5.0)
        maximum = max(minimum, _float_env("VISIONFLOW_SEGMENT_MAX_DURATION", 6.0, 2.0, 15.0))
        return cls(
            short_clip_threshold_sec=_float_env("VISIONFLOW_SEGMENT_SHORT_THRESHOLD_SEC", 9.0, 4.0, 15.0),
            max_segments_per_asset=_int_env("VISIONFLOW_SEGMENT_MAX_SEGMENTS", 6, 1, 12),
            max_frames_per_segment=_int_env("VISIONFLOW_SEGMENT_MAX_FRAMES", 3, 1, 5),
            segment_min_duration=minimum,
            segment_max_duration=maximum,
            ffmpeg_timeout_sec=_float_env("VISIONFLOW_SEGMENT_FFMPEG_TIMEOUT_SEC", 60.0, 10.0, 180.0),
        )


@dataclass
class SegmentOption:
    start_sec: float
    end_sec: float
    score: float = 0.0
    representative_frames: list[bytes] = field(default_factory=list, repr=False)
    reason: str = ""


@dataclass
class SegmentDecision:
    segment_start_sec: float
    segment_end_sec: float
    segment_score: float
    representative_frames: list[bytes] = field(default_factory=list, repr=False)
    segment_reason: str = ""
    analysis_mode: str = ""
    segments_evaluated: int = 0
    score_trace: list[dict[str, Any]] = field(default_factory=list)

    def audit_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value.pop("representative_frames", None)
        return value


class SegmentAnalyzer(ABC):
    @abstractmethod
    def analyze(
        self,
        source_path: Path,
        duration_sec: float,
        visual_intent: VisualIntent,
        embedding_service: Any | None = None,
    ) -> SegmentDecision: ...


class DefaultSegmentAnalyzer(SegmentAnalyzer):
    def __init__(self, config: SegmentConfig | None = None):
        self.config = config or SegmentConfig.from_env()

    def analyze(self, source_path, duration_sec, visual_intent, embedding_service=None) -> SegmentDecision:
        duration_sec = float(duration_sec)
        if duration_sec < self.config.segment_min_duration:
            raise RuntimeError("SEGMENT_SOURCE_TOO_SHORT")
        if duration_sec <= self.config.short_clip_threshold_sec:
            windows = [(0.0, min(duration_sec, self.config.segment_max_duration))]
            mode = "UNIFORM_SHORT_CLIP"
        else:
            try:
                windows = self._scene_windows(source_path, duration_sec)
                mode = "SCENE_DETECTION"
            except Exception as exc:
                logger.info("Scene detection unavailable; uniform window fallback: %s", type(exc).__name__)
                windows = self._uniform_windows(duration_sec)
                mode = "UNIFORM_WINDOW_FALLBACK"

        options: list[SegmentOption] = []
        text_embedding = embedding_service.embed_text(visual_intent.semantic_query) if embedding_service else None
        for start, end in windows[: self.config.max_segments_per_asset]:
            if end - start < self.config.segment_min_duration:
                continue
            frames = self._extract_frames(source_path, start, end)
            if not frames or self._all_black(frames):
                continue
            if embedding_service and text_embedding is not None:
                scores = [
                    embedding_service.similarity(text_embedding, embedding_service.embed_image(frame))
                    for frame in frames
                ]
                score = 0.65 * max(scores) + 0.35 * (sum(scores) / len(scores))
                reason = "VISUAL_EMBEDDING_MATCH"
                if score < 0.15:
                    continue
            else:
                score = 0.5
                reason = "UNIFORM_NO_EMBEDDING"
            options.append(SegmentOption(start, end, score, frames, reason))
        if not options:
            raise RuntimeError("NO_VALID_SEGMENT")
        selected = max(options, key=lambda option: option.score)
        return SegmentDecision(
            segment_start_sec=round(selected.start_sec, 3),
            segment_end_sec=round(selected.end_sec, 3),
            segment_score=round(selected.score, 4),
            representative_frames=selected.representative_frames,
            segment_reason=selected.reason,
            analysis_mode=mode,
            segments_evaluated=len(options),
            score_trace=[{
                "start_sec": round(option.start_sec, 3), "end_sec": round(option.end_sec, 3),
                "score": round(option.score, 4), "reason": option.reason,
            } for option in options],
        )

    def _uniform_windows(self, duration_sec: float) -> list[tuple[float, float]]:
        length = min(self.config.segment_max_duration, duration_sec)
        if duration_sec <= length:
            return [(0.0, duration_sec)]
        count = min(self.config.max_segments_per_asset, max(2, math.ceil(duration_sec / length)))
        max_start = duration_sec - length
        return [(max_start * index / (count - 1), max_start * index / (count - 1) + length) for index in range(count)]

    def _scene_windows(self, source_path: Path, duration_sec: float) -> list[tuple[float, float]]:
        from scenedetect import ContentDetector, SceneManager, open_video

        video = open_video(str(source_path))
        manager = SceneManager()
        manager.add_detector(ContentDetector())
        manager.detect_scenes(video)
        windows = []
        for start, end in manager.get_scene_list():
            left, right = start.get_seconds(), min(duration_sec, end.get_seconds())
            if right - left > self.config.segment_max_duration:
                right = left + self.config.segment_max_duration
            windows.append((left, right))
        if not windows:
            raise RuntimeError("SCENE_DETECTOR_NO_SCENES")
        return windows

    def _extract_frames(self, source_path: Path, start_sec: float, end_sec: float) -> list[bytes]:
        try:
            import cv2
        except ImportError as exc:
            raise RuntimeError("OPENCV_NOT_INSTALLED") from exc
        capture = cv2.VideoCapture(str(source_path))
        try:
            frames = []
            count = self.config.max_frames_per_segment
            for index in range(count):
                ratio = (index + 1) / (count + 1)
                capture.set(cv2.CAP_PROP_POS_MSEC, (start_sec + (end_sec - start_sec) * ratio) * 1000)
                ok, frame = capture.read()
                if ok:
                    encoded, buffer = cv2.imencode(".jpg", frame)
                    if encoded:
                        frames.append(buffer.tobytes())
            return frames
        finally:
            capture.release()

    @staticmethod
    def _all_black(frames: Sequence[bytes]) -> bool:
        try:
            import cv2
            import numpy as np
            return all(float(cv2.imdecode(np.frombuffer(frame, dtype=np.uint8), cv2.IMREAD_GRAYSCALE).mean()) < 3.0 for frame in frames)
        except Exception:
            return False


class AssetPreprocessor:
    def __init__(self, config: SegmentConfig | None = None):
        self.config = config or SegmentConfig.from_env()

    def prepare(self, source_path: Path, decision: SegmentDecision, output_path: Path) -> Path:
        from worker.config.render_profile import resolve_ffmpeg_exe, resolve_ffprobe_exe

        duration = decision.segment_end_sec - decision.segment_start_sec
        if duration < self.config.segment_min_duration or duration > self.config.segment_max_duration + 0.01:
            raise RuntimeError("SEGMENT_DURATION_INVALID")
        command = [
            resolve_ffmpeg_exe().replace('"', ''), "-y", "-ss", str(decision.segment_start_sec),
            "-i", str(source_path), "-t", str(duration), "-an", "-c:v", "libx264",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(output_path),
        ]
        result = subprocess.run(command, capture_output=True, text=True, timeout=self.config.ffmpeg_timeout_sec)
        if result.returncode != 0 or not output_path.exists() or output_path.stat().st_size <= 0:
            raise RuntimeError("FFMPEG_SEGMENT_TRIM_FAILED")
        probe = subprocess.run([
            resolve_ffprobe_exe().replace('"', ''), "-v", "error", "-show_entries", "format=duration",
            "-of", "json", str(output_path),
        ], capture_output=True, text=True, timeout=min(20.0, self.config.ffmpeg_timeout_sec))
        if probe.returncode != 0:
            raise RuntimeError("FFPROBE_SEGMENT_VALIDATION_FAILED")
        measured = float(json.loads(probe.stdout).get("format", {}).get("duration") or 0)
        if measured <= 0 or abs(measured - duration) > max(0.75, duration * 0.2):
            raise RuntimeError("PREPARED_SEGMENT_DURATION_MISMATCH")
        return output_path


def _int_env(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))


def _float_env(name: str, default: float, minimum: float, maximum: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))
