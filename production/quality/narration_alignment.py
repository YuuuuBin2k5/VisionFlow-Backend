"""Compare offline ASR of the rendered audio with the planned scene narration."""

import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from threading import BoundedSemaphore
import unicodedata

from production.remote_manifest import sha256_file

_recognizer_slot = BoundedSemaphore(1)


def _tokens(value: str) -> list[str]:
    return re.findall(r"[^\W_]+", unicodedata.normalize("NFC", value).casefold())


def _distance(expected: list[str], heard: list[str]) -> int:
    row = list(range(len(heard) + 1))
    for i, token in enumerate(expected, 1):
        next_row = [i]
        for j, actual in enumerate(heard, 1):
            next_row.append(min(row[j] + 1, next_row[j - 1] + 1, row[j - 1] + (token != actual)))
        row = next_row
    return row[-1]


def compare_narration(scenes, segments: list[dict]) -> list[dict]:
    timed_words = []
    for item in segments:
        start, end, text = item["start"], item["end"], item["text"]
        if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end and isinstance(text, str)):
            raise ValueError("Invalid recognizer word timestamp")
        timed_words.append(((start + end) / 2, text))
    findings = []
    for index, scene in enumerate(scenes, 1):
        expected = _tokens(scene.narration)
        heard = _tokens(" ".join(
            text for midpoint, text in timed_words if scene.timeline_start <= midpoint < scene.timeline_end
        ))
        available = bool(expected and heard and max(len(expected), len(heard)) <= 400)
        findings.append({
            "scene_index": scene.scene_index or index,
            "expected_words": len(expected),
            "recognized_words": len(heard),
            "word_error_rate": round(_distance(expected, heard) / len(expected), 3) if available else None,
        })
    return findings


def inspect_narration(video_path: Path, run, artifact, observations: dict) -> dict | None:
    configured = os.getenv("VISIONFLOW_LOCAL_NARRATION_MODEL")
    if not configured:
        return None
    model = Path(configured)
    if not model.is_absolute() or not (model / "model.bin").is_file() or not (model / "tokenizer.json").is_file():
        return {"status": "NOT_EVALUATED", "reason": "LOCAL_MODEL_UNAVAILABLE"}
    if (not 0 < artifact.duration_seconds <= 90 or not run.editor_plan.scenes
            or observations.get("artifact_sha256") != artifact.checksum_sha256
            or observations.get("review_revision") != run.review_revision
            or sha256_file(video_path) != artifact.checksum_sha256):
        return {"status": "NOT_EVALUATED", "reason": "ARTIFACT_OR_COVERAGE_UNSUPPORTED"}
    language = run.request.language.lower().split("-")[0]
    if not _recognizer_slot.acquire(blocking=False):
        return {"status": "NOT_EVALUATED", "reason": "LOCAL_TRANSCRIPTION_BUSY"}
    started = time.monotonic()
    try:
        result = subprocess.run(
            [sys.executable, "-m", "production.quality.narration_alignment", str(model), str(video_path), language],
            capture_output=True, check=True, timeout=30, encoding="utf-8",
            env={**os.environ, "HF_HUB_OFFLINE": "1", "PYTHONIOENCODING": "utf-8"},
        )
        scenes = compare_narration(run.editor_plan.scenes, json.loads(result.stdout))
    finally:
        _recognizer_slot.release()
    if not any(scene["word_error_rate"] is not None for scene in scenes):
        return {"status": "NOT_EVALUATED", "reason": "NO_RECOGNIZED_NARRATION"}
    return {"status": "ADVISORY", "artifact_sha256": artifact.checksum_sha256,
            "review_revision": run.review_revision, "language": language,
            "recognizer": "faster-whisper", "elapsed_ms": round((time.monotonic() - started) * 1000),
            "scenes": scenes}


if __name__ == "__main__":
    from faster_whisper import WhisperModel

    model_path, media_path, language = sys.argv[1:]
    recognizer = WhisperModel(model_path, device="cpu", compute_type="int8", local_files_only=True,
                              cpu_threads=2)
    segments, _ = recognizer.transcribe(media_path, language=language, vad_filter=True, beam_size=1,
                                        word_timestamps=True, condition_on_previous_text=False)
    print(json.dumps([
        {"start": word.start, "end": word.end, "text": word.word}
        for segment in segments for word in (segment.words or [])
    ]))
