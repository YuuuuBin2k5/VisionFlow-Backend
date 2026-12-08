"""
Final-Frame Semantic QC & Empty Canvas Detection for VisionFlow (Phase 7 - Section 8 & 9).
Samples 3 keyframes per scene (early, midpoint, late) from rendered MP4,
detects plain/solid canvas candidates. Semantic evaluation remains NOT_EVALUATED.
The is_pass flag covers pixel checks and sampling completeness only.
"""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from production.contracts import EditorPlan, QualityStatus, ShortAssetFallbackPolicy
from worker.config.render_profile import resolve_ffmpeg_exe

logger = logging.getLogger("visionflow.production.quality.frame_semantic_qc")


@dataclass
class FrameSample:
    scene_index: int
    sample_type: str  # early, mid, late
    timestamp_sec: float
    frame_path: str
    is_empty_canvas: bool = False
    variance_score: float = 0.0
    semantic_match: Optional[bool] = None
    vlm_feedback: Optional[str] = None


@dataclass
class FrameSemanticReport:
    total_frames_sampled: int
    empty_canvas_violations: int
    semantic_violations: int
    is_pass: bool
    expected_frames: int = 0
    semantic_status: QualityStatus = QualityStatus.NOT_EVALUATED
    samples: List[FrameSample] = field(default_factory=list)
    rejection_reasons: List[str] = field(default_factory=list)


class FrameSemanticQCEngine:
    """
    Inspects rendered video frames for physical visual coverage, canvas uniformity,
    and narrative concordance.
    """

    def __init__(self, ffmpeg_bin: Optional[str] = None):
        self.ffmpeg_bin = (ffmpeg_bin or resolve_ffmpeg_exe()).replace('"', '')

    def extract_scene_keyframes(
        self,
        video_path: Path,
        editor_plan: EditorPlan,
        output_dir: Path,
    ) -> List[Tuple[int, str, float, Path]]:
        """
        Samples early, mid, and late frames for each scene in the editor plan.
        """
        output_dir.mkdir(parents=True, exist_ok=True)
        keyframe_specs: List[Tuple[int, str, float, Path]] = []

        for position, scn in enumerate(editor_plan.scenes, 1):
            idx = scn.scene_index or position
            dur = scn.actual_duration_seconds or scn.duration_seconds or 3.0
            t_start = scn.timeline_start or 0.0

            # 3 sample points: early (+0.3s), mid, late (-0.3s)
            samples = [
                ("early", min(t_start + 0.3, t_start + dur * 0.2)),
                ("mid", t_start + (dur / 2.0)),
                ("late", max(t_start + 0.3, t_start + dur - 0.3)),
            ]

            for s_type, t_val in samples:
                img_name = f"kf_scene_{idx}_{s_type}.jpg"
                img_path = output_dir / img_name
                # Extract single frame with FFmpeg
                cmd = [
                    self.ffmpeg_bin, "-y",
                    "-ss", f"{t_val:.3f}",
                    "-i", str(video_path.resolve()),
                    "-vframes", "1",
                    "-q:v", "2",
                    str(img_path.resolve()),
                ]
                try:
                    subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=30)
                    if img_path.exists() and img_path.stat().st_size > 0:
                        keyframe_specs.append((idx, s_type, round(t_val, 3), img_path))
                except Exception as exc:
                    logger.warning("Failed to extract frame at %s: %s", t_val, exc)

        return keyframe_specs

    def analyze_frame_variance(self, image_path: Path) -> Tuple[bool, float]:
        """
        Detects solid / blank canvas without sufficient visual texture.
        Computes standard deviation of decoded RGB channels.
        A perfectly solid background has std deviation < 1.0.
        """
        from PIL import Image, ImageStat

        # Decode pixels: JPEG encoding bytes are not image statistics.
        with Image.open(image_path) as image:
            stats = ImageStat.Stat(image.convert("RGB"))
            std_v = max(stats.stddev)
        return std_v < 2.0, round(std_v, 2)

    def evaluate(
        self,
        video_path: Path,
        editor_plan: EditorPlan,
        temp_dir: Optional[Path] = None,
    ) -> FrameSemanticReport:
        """
        Performs full Phase 7 Section 8 & 9 evaluation.
        """
        work_dir = temp_dir or (video_path.parent / "qc_frames")
        extracted = self.extract_scene_keyframes(video_path, editor_plan, work_dir)

        samples: List[FrameSample] = []
        empty_violations = 0
        semantic_violations = 0
        rejection_reasons: List[str] = []
        expected_frames = 3 * len(editor_plan.scenes)
        if not expected_frames or len(extracted) != expected_frames:
            rejection_reasons.append(
                f"FRAME_COVERAGE_INCOMPLETE: sampled {len(extracted)} of {expected_frames} required frames."
            )

        # Find which scenes are explicitly designed as Graphic Fallback
        graphic_fallback_scenes = set()
        for position, scn in enumerate(editor_plan.scenes, 1):
            for sht in scn.shots:
                if (
                    getattr(sht, "is_graphic_fallback", False)
                    or getattr(sht, "fallback_policy", None) == ShortAssetFallbackPolicy.GRAPHIC_FALLBACK
                    or getattr(sht, "provider", None) == "graphic_fallback"
                ):
                    graphic_fallback_scenes.add(scn.scene_index or position)

        for s_idx, s_type, t_val, img_path in extracted:
            try:
                is_empty, var_score = self.analyze_frame_variance(img_path)
            except Exception:
                rejection_reasons.append(f"FRAME_DECODE_FAILED: scene {s_idx} at {t_val}s.")
                continue

            # Rule: Solid empty canvas is a violation UNLESS explicitly planned as graphic fallback
            if is_empty and s_idx not in graphic_fallback_scenes:
                empty_violations += 1
                rejection_reasons.append(
                    f"Scene {s_idx} ({s_type} frame at {t_val}s): Empty solid canvas detected without visual coverage."
                )

            sample = FrameSample(
                scene_index=s_idx,
                sample_type=s_type,
                timestamp_sec=t_val,
                frame_path=str(img_path.resolve()),
                is_empty_canvas=is_empty,
                variance_score=var_score,
                semantic_match=None,
                vlm_feedback="Semantic evaluation not configured; human review required.",
            )
            samples.append(sample)

        is_pass = not rejection_reasons and len(samples) == expected_frames and expected_frames > 0
        return FrameSemanticReport(
            total_frames_sampled=len(samples),
            expected_frames=expected_frames,
            empty_canvas_violations=empty_violations,
            semantic_violations=semantic_violations,
            is_pass=is_pass,
            samples=samples,
            rejection_reasons=rejection_reasons,
        )


frame_semantic_qc = FrameSemanticQCEngine()
