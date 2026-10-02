"""Central rights policy for internal Asset Resolver candidates.

Provider adapters normalize metadata only.  This module is the sole Phase-2
authority deciding whether automated production may use a candidate.
"""
from __future__ import annotations

from enum import Enum
from typing import Any


class LicenseDecision(str, Enum):
    ALLOW = "ALLOW"
    MANUAL_REVIEW = "MANUAL_REVIEW"
    REJECT = "REJECT"


class LicenseGate:
    """Conservative automated-use policy; incomplete rights never auto-pass."""

    def evaluate(self, candidate: Any) -> LicenseDecision:
        provider = str(getattr(candidate, "provider", ""))
        license_id = " ".join(str(getattr(candidate, "license_id", "")).lower().split())
        rights_status = str(getattr(candidate, "rights_status", "")).upper()
        commercial = getattr(candidate, "commercial_use_allowed", None)
        derivatives = getattr(candidate, "derivatives_allowed", None)
        third_party = bool(getattr(candidate, "third_party_warning", False))

        if provider == "internet_archive" and getattr(candidate, "collection_allowlisted", None) is not True:
            return LicenseDecision.REJECT

        if rights_status in {"REJECT", "BLOCKED", "COPYRIGHTED"}:
            return LicenseDecision.REJECT
        # Explicit normalized restrictions always override a familiar license
        # label.  Provider metadata can be more specific than the label and
        # must never be weakened by the automated allowlist below.
        if commercial is False or derivatives is False:
            return LicenseDecision.REJECT
        if third_party:
            return LicenseDecision.MANUAL_REVIEW

        # Phase-2 Commons automated allowlist. CC BY-SA/GFDL/custom remain manual.
        if "cc by-sa" in license_id or "cc-by-sa" in license_id or "gfdl" in license_id:
            return LicenseDecision.MANUAL_REVIEW
        if "public domain" in license_id or license_id in {"pd", "pdm"}:
            return LicenseDecision.ALLOW
        if "cc0" in license_id or "cc zero" in license_id:
            return LicenseDecision.ALLOW
        if ("cc by" in license_id or "cc-by" in license_id) and "sa" not in license_id:
            if not str(getattr(candidate, "attribution_text", "")).strip():
                return LicenseDecision.MANUAL_REVIEW
            return LicenseDecision.ALLOW

        # Existing stock providers keep their established approved licenses.
        if license_id in {"pexels license", "pixabay content license"}:
            return LicenseDecision.ALLOW

        # Explicit normalized permissions may allow a non-allowlisted source,
        # but absence/ambiguity never becomes ALLOW.
        if commercial is True and derivatives is True and getattr(candidate, "license_url", ""):
            return LicenseDecision.ALLOW
        return LicenseDecision.MANUAL_REVIEW
