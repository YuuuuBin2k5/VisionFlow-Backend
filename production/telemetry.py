"""
Cost & Latency Telemetry for VisionFlow Auto Production System (Phase 7 - Section 18, 19, 20).
Tracks granular compute, LLM/VLM, TTS, and stock API costs per video and output minute,
computes P50/P95 stage latencies, and logs config-driven model provider routing.
"""

from __future__ import annotations

import logging
import math
import statistics
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from production.contracts import (
    CostTelemetry,
    LatencyTelemetry,
    ProductionRun,
    ProviderRoutingRecord,
)

logger = logging.getLogger("visionflow.production.telemetry")


def complete_mean(values):
    if not values or any(not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) for v in values):
        return None
    return round(sum(values) / len(values), 4)


# Legacy reference estimates retained for historical tests/reports only.
# Runtime authorization uses versioned operator-configured spend allowances.
HISTORICAL_TEXT_RATES = {
    "gemini-1.5-flash": {"prompt_1k": 0.000075, "completion_1k": 0.0003},
    "gemini-1.5-pro": {"prompt_1k": 0.00125, "completion_1k": 0.005},
    "gpt-4o": {"prompt_1k": 0.005, "completion_1k": 0.015},
}


class CostTracker:
    """
    Tracks and aggregates dollar costs and compute resource utilization per video.
    """

    def __init__(self):
        self._records: List[ProviderRoutingRecord] = []

    def record_llm_call(
        self,
        stage: str,
        provider: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        latency_ms: int,
        fallback_used: bool = False,
        fallback_reason: Optional[str] = None,
    ) -> ProviderRoutingRecord:
        if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in (prompt_tokens, completion_tokens)):
            raise ValueError('Measured nonnegative token counts are required')
        rates = HISTORICAL_TEXT_RATES.get(model)
        cost = ((prompt_tokens * rates['prompt_1k'] + completion_tokens * rates['completion_1k']) / 1000.0
                if rates and 'prompt_1k' in rates and 'completion_1k' in rates else None)
        rec = ProviderRoutingRecord(
            stage=stage,
            provider=provider,
            model=model,
            fallback_used=fallback_used,
            fallback_reason=fallback_reason,
            latency_ms=latency_ms,
            cost_usd=round(cost, 6) if cost is not None else None,
            cost_basis='HISTORICAL_REFERENCE_ESTIMATE' if cost is not None else 'UNPRICED',
        )
        self._records.append(rec)
        return rec

    def build_telemetry(
        self,
        video_duration_seconds: float,
        render_seconds: float = 0.0,
        tts_chars: int = 0,
        stock_requests: int = 0,
    ) -> CostTelemetry:
        known = [r.cost_usd for r in self._records if r.cost_usd is not None]
        # Recorded LLM reference estimates do not cover voice, licenses,
        # storage, render hardware or every provider call in a whole video.
        return CostTelemetry(
            accounting_basis='PARTIAL_REFERENCE_ESTIMATE' if known else 'UNMEASURED',
            known_cost_estimate_usd=round(sum(known), 6) if known else None,
            priced_call_count=len(known), recorded_call_count=len(self._records),
            llm_cost_usd=round(sum(known), 6) if known and len(known) == len(self._records) else None,
            render_compute_seconds=round(render_seconds, 2), tts_characters=tts_chars,
            stock_assets_requested=stock_requests, records=list(self._records),
        )


class LatencyTracker:
    """
    Measures pipeline execution durations per stage and computes P50/P95 distributions.
    """

    @staticmethod
    def calculate_telemetry(stage_durations: Dict[str, int]) -> LatencyTelemetry:
        if not stage_durations:
            return LatencyTelemetry()

        values = sorted(stage_durations.values())
        total_ms = sum(values)

        p50 = statistics.median(values) if values else 0.0
        # P95 estimation
        idx_p95 = int(len(values) * 0.95)
        p95 = values[min(idx_p95, len(values) - 1)]

        bottleneck = max(stage_durations.items(), key=lambda x: x[1])[0] if stage_durations else None

        return LatencyTelemetry(
            total_pipeline_duration_ms=total_ms,
            stage_durations_ms=stage_durations,
            p50_stage_duration_ms=round(p50, 1),
            p95_stage_duration_ms=round(p95, 1),
            bottleneck_stage=bottleneck,
        )


class ProviderRouter:
    """
    Config-driven routing for model providers with strict fallback provenance.
    """

    def __init__(self, primary_provider: str = "gemini", secondary_provider: str = "local_heuristic"):
        self.primary_provider = primary_provider
        self.secondary_provider = secondary_provider

    def route_call(self, stage: str, allow_cloud: bool = True) -> Dict[str, Any]:
        if allow_cloud and self.primary_provider == "gemini":
            return {
                "provider": "gemini",
                "model": "gemini-1.5-flash",
                "is_fallback": False,
            }
        return {
            "provider": self.secondary_provider,
            "model": "rule_based_deterministic",
            "is_fallback": True,
            "fallback_reason": "CLOUD_NOT_PERMITTED_OR_UNAVAILABLE",
        }


# Global instances
cost_tracker = CostTracker()
latency_tracker = LatencyTracker()
provider_router = ProviderRouter()
