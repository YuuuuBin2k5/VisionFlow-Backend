"""Bounded finalist-only visual verification for Asset Resolver V2.

The verifier returns structured observations only.  It cannot search for
assets, alter provenance, or create factual narration.
"""
from __future__ import annotations

import io
import json
from abc import ABC, abstractmethod
from enum import Enum
from typing import Any, Sequence

from pydantic import BaseModel, Field

from production.contracts import VisualIntent
from production.credential_resolver import ScopedProviderCredential


class VerificationRisk(str, Enum):
    LOW = "Low"
    MEDIUM = "Medium"
    HIGH = "High"


class VerificationReasonCode(str, Enum):
    VERIFIED = "VERIFIED"
    WRONG_ENTITY = "WRONG_ENTITY"
    WRONG_ACTION = "WRONG_ACTION"
    WRONG_ERA = "WRONG_ERA"
    MODERN_OBJECT_CONFLICT = "MODERN_OBJECT_CONFLICT"
    LOCATION_CONFLICT = "LOCATION_CONFLICT"
    PROMINENT_TEXT_OR_LOGO = "PROMINENT_TEXT_OR_LOGO"
    GENERIC_CONTEXT = "GENERIC_CONTEXT"
    MISLEADING_EVIDENCE = "MISLEADING_EVIDENCE"
    COMPOSITION_MISMATCH = "COMPOSITION_MISMATCH"


class VisualVerificationResult(BaseModel):
    entity_match: bool | None = None
    action_match: bool | None = None
    era_conflict: bool = False
    modern_object_conflict: bool = False
    location_conflict: bool = False
    prominent_text_or_logo: bool = False
    evidence_specificity: float = Field(default=0.0, ge=0.0, le=1.0)
    generic_context: bool = False
    misleading_evidence_risk: VerificationRisk = VerificationRisk.LOW
    composition_match: bool | None = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    reason_codes: list[VerificationReasonCode] = Field(default_factory=list)


class VisualVerifier(ABC):
    provider_name: str = "unknown"
    model_id: str = "unknown"
    model_version: str = "unknown"

    @abstractmethod
    def verify(
        self,
        frames: Sequence[bytes],
        visual_intent: VisualIntent,
        context: dict[str, Any],
    ) -> VisualVerificationResult: ...


class GeminiVisualVerifier(ScopedProviderCredential, VisualVerifier):
    """Optional Gemini implementation; business logic depends only on VisualVerifier."""

    provider_name = "gemini"

    def __init__(self, api_key: str | None = None, model_id: str | None = None):
        from production.credential_resolver import get_gemini_api_key

        self.api_key = api_key
        from production.provider_routing import gemini_model
        self.model_id = model_id or gemini_model('visual_verifier')
        self.model_version = self.model_id

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def verify(
        self,
        frames: Sequence[bytes],
        visual_intent: VisualIntent,
        context: dict[str, Any],
    ) -> VisualVerificationResult:
        key = self.api_key
        if not key or not frames:
            raise RuntimeError("VLM_NOT_CONFIGURED")
        from production.provider_routing import create_gemini_client, gemini_generation_config
        from PIL import Image

        images = []
        for frame in frames[:3]:
            with Image.open(io.BytesIO(frame)) as opened:
                images.append(opened.convert("RGB").copy())
        prompt = {
            "task": "Verify only what is visibly present in finalist frames.",
            "constraints": [
                "Do not identify dates, artifact identity, historical meaning, or provenance.",
                "Do not add facts. Return JSON fields only.",
            ],
            "requested_visual": visual_intent.model_dump(mode="json"),
            "candidate_context": {
                "evidence_status": context.get("evidence_status"),
                "evidence_authority": context.get("evidence_authority"),
                "media_type": context.get("media_type"),
            },
            "output_schema": VisualVerificationResult.model_json_schema(),
        }
        client = create_gemini_client(key)
        try:
            response = client.models.generate_content(
                model=self.model_id,
                contents=images + [json.dumps(prompt, ensure_ascii=False)],
                config=gemini_generation_config('visual_verifier', self.model_id),
            )
            return VisualVerificationResult.model_validate_json(response.text)
        finally:
            client.close()
            for image in images:
                image.close()
