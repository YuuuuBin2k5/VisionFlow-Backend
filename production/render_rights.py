"""Bind normalized provider permission metadata to the actual render inputs."""

import re
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from production.contracts import StageStatus
from production.license_gate import LicenseDecision, LicenseGate
from production.remote_manifest import Checksum, PortableRenderManifest


class StockRightsReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    checksum_sha256: Checksum
    provider: str
    provider_asset_id: str
    source_url: str
    license_id: str
    license_url: str
    attribution: str

    @field_validator("source_url", "license_url")
    @classmethod
    def validate_public_reference(cls, value: str) -> str:
        parts = urlsplit(value)
        if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
                or parts.fragment or parts.query or any(ord(char) < 33 for char in value)):
            raise ValueError("Public HTTPS reference required")
        return value


def stock_rights_receipt(candidate) -> dict | None:
    """Issue from a fresh provider materialization and the existing permission gate."""
    if (candidate.license_decision != LicenseDecision.ALLOW or LicenseGate().evaluate(candidate) != LicenseDecision.ALLOW
            or candidate.commercial_use_allowed is not True or candidate.derivatives_allowed is not True
            or candidate.attribution_required is not False or candidate.share_alike is not False
            or candidate.third_party_warning or candidate.prominent_branding or candidate.identifiable_person_warning
            or not candidate.materialized_sha256 or not candidate.local_path):
        return None
    if not all(isinstance(value, str) and value.strip() for value in (
        candidate.provider, candidate.provider_asset_id, candidate.license_id, candidate.attribution_text,
    )):
        return None
    try:
        receipt = StockRightsReceipt(
            checksum_sha256=candidate.materialized_sha256, provider=candidate.provider,
            provider_asset_id=candidate.provider_asset_id, source_url=candidate.source_url,
            license_id=candidate.license_id, license_url=candidate.license_url,
            attribution=" ".join(candidate.attribution_text.split()),
        )
    except ValidationError:
        return None
    return receipt.model_dump(mode="json")


def matching_visual_receipt(value, checksum: str) -> dict | None:
    try:
        receipt = StockRightsReceipt.model_validate(value)
    except ValidationError:
        return None
    if receipt.checksum_sha256 != checksum:
        return None
    return receipt.model_dump(mode="json")


def evaluated_render_inputs(run, manifest: PortableRenderManifest, visual_receipts: dict) -> dict | None:
    spec = manifest.render_spec
    if (manifest.run_id != run.id or spec.is_graphic_fallback or spec.bgm_artifact_id or not spec.video_sources
            or not spec.audio_sources):
        return None
    artifacts = {artifact.artifact_id: artifact for artifact in manifest.artifacts}
    visuals = []
    for visual in spec.video_sources:
        digest = artifacts[visual.artifact_id].checksum_sha256
        receipt = matching_visual_receipt(visual_receipts.get(visual.artifact_id), digest)
        if receipt is None:
            return None
        visuals.append({"artifact_id": visual.artifact_id, **receipt})
    tts_stage = next((stage for stage in run.stages if stage.stage_name == "tts_timing"), None)
    if not tts_stage or tts_stage.status != StageStatus.COMPLETED or tts_stage.run_id != run.id:
        return None
    generated = []
    for item in (tts_stage.output_json or {}).get("items", []):
        digest = item.get("checksum_sha256") if isinstance(item, dict) else None
        if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            return None
        generated.append(digest)
    audio = [artifacts[ref].checksum_sha256 for ref in spec.audio_sources]
    if not audio or audio != generated:
        return None
    return {"visuals": visuals, "narration_checksums": audio}
