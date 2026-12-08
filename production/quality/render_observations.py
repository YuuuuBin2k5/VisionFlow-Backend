"""Measured frame and audio evidence from a checksum-verified MP4."""

from array import array
from collections import defaultdict
from pathlib import Path
import subprocess
import sys

from production.remote_manifest import sha256_file

SAMPLE_RATE = 8000
MAX_DURATION_SECONDS = 3600
AUDIBLE_SAMPLE = 128  # Approximately -48 dBFS at 16-bit PCM.


def observe_rendered_scenes(video_path: Path, run, artifact, frame_report, ffmpeg_bin: str) -> dict | None:
    if not artifact.checksum_sha256 or not run.editor_plan or not 0 < artifact.duration_seconds <= MAX_DURATION_SECONDS:
        return None
    if sha256_file(video_path) != artifact.checksum_sha256:
        return None
    if not frame_report.samples:
        return None

    frames = defaultdict(list)
    for sample in frame_report.samples:
        frames[sample.scene_index].append({
            "time_seconds": sample.timestamp_sec,
            "kind": sample.sample_type,
            "uniform_canvas": sample.is_empty_canvas,
            "sha256": sha256_file(Path(sample.frame_path)),
        })

    # At most about 58 MB at the supported duration limit; one decode per video.
    command = [
        ffmpeg_bin, "-nostdin", "-v", "error", "-i", str(video_path),
        "-map", "0:a:0", "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE),
        "-t", str(min(MAX_DURATION_SECONDS, artifact.duration_seconds + 0.5)),
        "-f", "s16le", "pipe:1",
    ]
    decoded = subprocess.run(command, capture_output=True, check=True, timeout=30)
    audio = array("h")
    audio.frombytes(decoded.stdout)
    if sys.byteorder != "little":
        audio.byteswap()
    scenes = []
    for index, scene in enumerate(run.editor_plan.scenes, 1):
        sequence = scene.scene_index or index
        start = scene.timeline_start
        end = scene.timeline_end
        first = round(start * SAMPLE_RATE)
        last = round(end * SAMPLE_RATE)
        window = audio[first:min(last, len(audio))]
        coverage = len(window) / (last - first) if last > first else 0
        audible = sum(abs(sample) >= AUDIBLE_SAMPLE for sample in window)
        scenes.append({
            "scene_index": sequence,
            "start_seconds": start,
            "end_seconds": end,
            "audio_coverage": round(coverage, 3),
            "audible_fraction": round(audible / len(window), 3) if window else None,
            "frames": frames.get(sequence, []),
        })
    return {
        "version": 1,
        "artifact_sha256": artifact.checksum_sha256,
        "review_revision": run.review_revision,
        "audio_sample_rate_hz": SAMPLE_RATE,
        "audible_sample_threshold": AUDIBLE_SAMPLE,
        "scenes": scenes,
    }
