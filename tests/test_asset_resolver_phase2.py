from __future__ import annotations

import asyncio
import json

import pytest

from production.contracts import VisualIntent
from production.license_gate import LicenseDecision, LicenseGate
from production.stock_pipeline import (
    EvidenceAuthority,
    EvidenceStatus,
    FederatedStockResolver,
    NASAMediaProvider,
    NormalizedAssetCandidate,
    StockProvider,
    WikimediaCommonsProvider,
    classify_candidate_evidence,
    classify_evidence_status,
    to_legacy_candidate,
    write_credits_manifest,
)


def make_candidate(provider: str, asset_id: str, *, license_id: str, metadata: str) -> NormalizedAssetCandidate:
    return NormalizedAssetCandidate(
        provider=provider, provider_asset_id=asset_id,
        source_url=f"https://source.test/{asset_id}", preview_url=f"https://preview.test/{asset_id}.jpg",
        download_url=f"https://download.test/{asset_id}.mp4", creator="Archive Creator",
        collection="Archive Collection", width=1080, height=1920, duration_sec=8,
        license_id=license_id, license_url="https://license.test/",
        attribution_text="Archive attribution", metadata_text=metadata,
    )


def evidence_intent(*, exact: bool = False) -> VisualIntent:
    return VisualIntent(
        id="evidence-1", scene_id="scene-1", visual_role="document",
        description="The Apollo 11 mission instrument scan is visible",
        search_query_en="Apollo 11 mission instrument scan",
        subjects=["Apollo 11 instrument"], actions=["scan"], setting="space mission archive",
        must_show=["exact Apollo 11 instrument"] if exact else [],
        fact_refs=["claim-1"] if exact else [],
    )


class StaticProvider(StockProvider):
    def __init__(self, name: str, candidates=None, failure: Exception | None = None):
        self.name = name
        self.candidates = candidates or []
        self.failure = failure

    async def search(self, query: str, limit: int):
        if self.failure:
            raise self.failure
        return self.candidates

    def normalize(self, raw):
        raise NotImplementedError

    async def download(self, candidate, destination, *, preview=False):
        destination.write_bytes(b"media")
        return destination


def test_wikimedia_normalization_preserves_rights_and_source():
    candidate = WikimediaCommonsProvider().normalize({
        "pageid": 42, "title": "File:Apollo instrument.jpg",
        "imageinfo": [{
            "url": "https://upload.wikimedia.org/instrument.jpg",
            "thumburl": "https://upload.wikimedia.org/instrument-thumb.jpg",
            "descriptionurl": "https://commons.wikimedia.org/wiki/File:Apollo_instrument.jpg",
            "width": 2000, "height": 3000, "mime": "image/jpeg", "mediatype": "BITMAP",
            "extmetadata": {
                "LicenseShortName": {"value": "CC BY 4.0"},
                "LicenseUrl": {"value": "https://creativecommons.org/licenses/by/4.0/"},
                "Artist": {"value": "<b>Jane Archivist</b>"},
                "Credit": {"value": "Museum collection"},
                "ImageDescription": {"value": "Apollo instrument scan"},
            },
        }],
    })
    assert candidate.provider == "wikimedia"
    assert candidate.provider_asset_id == "42"
    assert candidate.media_type == "image"
    assert candidate.creator == "Jane Archivist"
    assert candidate.license_id == "CC BY 4.0"
    assert candidate.source_url.endswith("File:Apollo_instrument.jpg")
    assert candidate.evidence_authority == EvidenceAuthority.AUTHORITATIVE_ARCHIVE


def test_nasa_normalization_preserves_warnings_and_metadata():
    candidate = NASAMediaProvider().normalize({
        "href": "https://images-api.nasa.gov/asset/APOLLO-1",
        "data": [{
            "nasa_id": "APOLLO-1", "media_type": "video", "title": "Apollo mission",
            "description": "Third party footage used with permission; astronaut crew visible",
            "keywords": ["Apollo", "mission"], "center": "JSC", "secondary_creator": "NASA/JSC",
        }],
        "links": [{"rel": "preview", "href": "https://images-assets.nasa.gov/preview.jpg"}],
        "asset_urls": ["https://images-assets.nasa.gov/APOLLO-1~orig.mp4"],
    })
    assert candidate.provider_asset_id == "APOLLO-1"
    assert candidate.collection == "JSC"
    assert candidate.third_party_warning is True
    assert candidate.identifiable_person_warning is True
    assert candidate.download_url.endswith(".mp4")
    assert candidate.evidence_authority == EvidenceAuthority.PRIMARY_SOURCE


@pytest.mark.parametrize("license_id", ["Public Domain", "CC0 1.0", "CC BY 4.0"])
def test_license_gate_phase2_allowlist(license_id):
    assert LicenseGate().evaluate(make_candidate("wikimedia", "allowed", license_id=license_id, metadata="artifact")) == LicenseDecision.ALLOW


def test_license_gate_does_not_auto_pass_share_alike_or_unknown():
    gate = LicenseGate()
    assert gate.evaluate(make_candidate("wikimedia", "sa", license_id="CC BY-SA 4.0", metadata="artifact")) == LicenseDecision.MANUAL_REVIEW
    assert gate.evaluate(make_candidate("wikimedia", "unknown", license_id="Unknown", metadata="artifact")) == LicenseDecision.MANUAL_REVIEW


def test_explicit_restrictions_override_allowlisted_license_labels():
    gate = LicenseGate()
    no_commercial = make_candidate("wikimedia", "cc-by-nc", license_id="CC BY 4.0", metadata="artifact")
    no_commercial.commercial_use_allowed = False
    no_derivatives = make_candidate("pexels", "stock-nd", license_id="Pexels License", metadata="artifact")
    no_derivatives.derivatives_allowed = False

    assert gate.evaluate(no_commercial) == LicenseDecision.REJECT
    assert gate.evaluate(no_derivatives) == LicenseDecision.REJECT


def test_cc_by_without_attribution_is_not_auto_allowed():
    item = make_candidate("wikimedia", "missing-credit", license_id="CC BY 4.0", metadata="artifact")
    item.attribution_text = ""

    assert LicenseGate().evaluate(item) == LicenseDecision.MANUAL_REVIEW


def test_nasa_unclear_third_party_media_does_not_auto_pass():
    item = make_candidate("nasa", "nasa-1", license_id="NASA Media Usage Guidelines", metadata="mission")
    item.third_party_warning = True
    assert LicenseGate().evaluate(item) != LicenseDecision.ALLOW


def test_existing_evidence_classification_stays_conservative():
    assert classify_evidence_status("pexels") == EvidenceStatus.CONTEXT_ONLY
    assert classify_evidence_status("fal_ai") == EvidenceStatus.ILLUSTRATIVE_RECONSTRUCTION


def test_authoritative_but_unrelated_asset_is_not_real_evidence():
    item = make_candidate("wikimedia", "unrelated", license_id="Public Domain", metadata="modern city traffic")
    item.license_decision = LicenseDecision.ALLOW
    item.lexical_score = 0.0
    assert classify_candidate_evidence(item, evidence_intent()) == EvidenceStatus.CONTEXT_ONLY


def test_real_evidence_beats_slightly_prettier_generic_for_document_scene():
    evidence = make_candidate("wikimedia", "evidence", license_id="Public Domain", metadata="Apollo 11 mission instrument scan")
    evidence.width, evidence.height = 900, 1600
    generic = make_candidate("pexels", "generic", license_id="Pexels License", metadata="Apollo mission instrument scan")
    resolver = FederatedStockResolver([
        StaticProvider("wikimedia", [evidence]), StaticProvider("pexels", [generic]),
    ])
    candidates, _ = asyncio.run(resolver.candidates_for_intent(evidence_intent(), prefer_real_evidence=True))
    assert candidates[0].provider == "wikimedia"
    assert candidates[0].evidence_status == EvidenceStatus.REAL_EVIDENCE


def test_high_misleading_evidence_risk_cannot_auto_select():
    generic = make_candidate("pexels", "random-exact-looking", license_id="Pexels License", metadata="Apollo 11 instrument scan")
    resolver = FederatedStockResolver([StaticProvider("pexels", [generic])])
    candidates, diagnostics = asyncio.run(resolver.candidates_for_intent(evidence_intent(exact=True), prefer_real_evidence=True))
    assert candidates == []
    assert diagnostics["misleading_evidence_rejections"]


def test_credits_preserve_actual_provider_and_renderer_contract(tmp_path):
    item = make_candidate("wikimedia", "commons-42", license_id="CC BY 4.0", metadata="Apollo instrument")
    item.license_decision = LicenseDecision.ALLOW
    item.evidence_status = EvidenceStatus.REAL_EVIDENCE
    item.evidence_authority = EvidenceAuthority.AUTHORITATIVE_ARCHIVE
    item.local_path = "visionflow/production/stock/run/scene/asset.jpg"
    path = write_credits_manifest("run-1", [("scene-1", item)], root=tmp_path)
    credit = json.loads(path.read_text(encoding="utf-8"))["assets"][0]
    assert credit["provider"] == "wikimedia"
    assert credit["evidence_authority"] == "AUTHORITATIVE_ARCHIVE"
    renderer_candidate = to_legacy_candidate(item).model_dump(mode="json")
    assert renderer_candidate["provider"] == "pexels_stock"
    assert "evidence_authority" not in renderer_candidate
    assert renderer_candidate["provenance"]["provider"] == "wikimedia"


def test_authoritative_provider_network_failure_is_isolated():
    healthy = make_candidate("pexels", "healthy", license_id="Pexels License", metadata="Apollo mission context")
    resolver = FederatedStockResolver([
        StaticProvider("wikimedia", failure=TimeoutError("network")),
        StaticProvider("pexels", [healthy]),
    ])
    candidates, diagnostics = asyncio.run(resolver.candidates_for_intent(evidence_intent()))
    assert candidates and candidates[0].provider == "pexels"
    assert any(error.startswith("wikimedia:") for error in diagnostics["provider_errors"])


def test_phase2_provider_flags_are_profile_scoped():
    from production.channel_profile import channel_profile_registry

    yuubin = channel_profile_registry.get_profile("goc_chiem_nghiem_yuubin")
    other = channel_profile_registry.get_profile("asinmochii_boni")
    assert yuubin.asset_resolver_v2 and yuubin.wikimedia_enabled and yuubin.nasa_enabled
    assert other.wikimedia_enabled is False
    assert other.nasa_enabled is False
