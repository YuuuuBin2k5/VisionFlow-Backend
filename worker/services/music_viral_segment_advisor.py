import json
import re
from pathlib import Path

from worker.services.guarded_text_provider import WorkerProviderGateError


class MusicViralSegmentAdvisor:
    """
    Hỏi Gemini để lấy gợi ý đoạn hook/điệp khúc/drop có khả năng viral.
    Service này chỉ trả hint có cấu trúc; AudioSignalService vẫn là nơi chốt biên cắt an toàn.
    """

    def suggest_segment(self, audio_path: str, song_title: str = "", artist_name: str = "") -> dict | None:
        # Audio upload, token preflight and billing meter are not integrated.
        # Block before any file upload/network action; local signal analysis is
        # the caller's existing optional alternative, not an AI verification.
        raise WorkerProviderGateError('WORKER_AUDIO_METER_REQUIRED')

    def _extract_json_object(self, text: str) -> dict:
        match = re.search(r"\{[\s\S]*\}", text)
        if not match:
            raise RuntimeError("Gemini không trả JSON object")
        parsed = json.loads(match.group(0))
        if not isinstance(parsed, dict):
            raise RuntimeError("Gemini trả dữ liệu không phải object")
        return parsed

    def _normalize_hint(self, hint: dict, model_name: str) -> dict:
        start = max(0.0, float(hint.get("start", 0.0)))
        end = max(start, float(hint.get("end", start)))
        peak_start = max(start, float(hint.get("peak_start", start)))
        peak_end = max(peak_start, float(hint.get("peak_end", end)))
        return {
            "start": round(start, 3),
            "end": round(end, 3),
            "peak_start": round(peak_start, 3),
            "peak_end": round(peak_end, 3),
            "reason": str(hint.get("reason", "")).strip()[:240],
            "source": "gemini",
            "model": model_name,
        }
