from __future__ import annotations

import asyncio
import json

from production.contracts import VisualIntent
from production.license_gate import LicenseDecision, LicenseGate
from production.segment_intelligence import SegmentDecision
from production.stock_pipeline import (
    EvidenceAuthority,
    FederatedStockResolver,
    InternetArchiveProvider,
    LibraryOfCongressProvider,
    to_legacy_candidate,
    write_credits_manifest,
)


def loc_fixture(rights="Public Domain", size="1024"):
    return {
        "item_id": "loc-123", "id": "https://www.loc.gov/item/loc-123/",
        "title": "Historic excavation film", "creator": ["Archive Camera Unit"],
        "date": "1924", "description": ["Excavation documentation"],
        "rights_advisory": [rights] if rights else [],
        "access_advisory": [], "format": ["Film, Video"],
        "partof": ["Historic Film Collection"],
        "image_url": ["https://tile.loc.gov/thumb.jpg"],
        "resources": [{"files": [[{
            "url": "https://tile.loc.gov/storage-services/video.mp4", "size": size,
            "duration": 30, "width": 1920, "height": 1080, "format": "MPEG-4",
            "mimetype": "video/mp4",
        }]]}],
    }


def test_loc_rights_and_resource_normalization():
    item = LibraryOfCongressProvider().normalize(loc_fixture())
    assert item.provider == "loc"
    assert item.provider_asset_id == "loc-123"
    assert item.source_url == "https://www.loc.gov/item/loc-123/"
    assert item.download_url.endswith("video.mp4")
    assert item.creator == "Archive Camera Unit"
    assert item.collection == "Historic Film Collection"
    assert item.date == "1924"
    assert item.license_id == "Public Domain"
    assert item.evidence_authority == EvidenceAuthority.AUTHORITATIVE_ARCHIVE


def test_loc_unknown_rights_do_not_auto_allow():
    item = LibraryOfCongressProvider().normalize(loc_fixture(rights=""))
    assert LicenseGate().evaluate(item) != LicenseDecision.ALLOW


def test_loc_oversized_source_is_not_selected():
    item = LibraryOfCongressProvider(max_download_bytes=100).normalize(loc_fixture(size="1000"))
    assert item.download_url == ""


def test_internet_archive_collection_not_allowlisted_is_rejected():
    provider = InternetArchiveProvider(allowlisted_collections=["approved_collection"])
    item = provider.normalize({
        "identifier": "item-1", "collection": ["random_uploads"],
        "licenseurl": "https://creativecommons.org/publicdomain/mark/1.0/",
        "mediatype": "movies", "title": "Historic footage",
    })
    assert item.collection_allowlisted is False
    assert LicenseGate().evaluate(item) == LicenseDecision.REJECT


def test_allowlisted_public_domain_archive_item_is_eligible():
    provider = InternetArchiveProvider(allowlisted_collections=["approved_collection"])
    item = provider.normalize({
        "identifier": "item-2", "collection": ["approved_collection"],
        "licenseurl": "https://creativecommons.org/publicdomain/mark/1.0/",
        "mediatype": "movies", "title": "Historic footage", "creator": "Archive creator",
    })
    assert item.collection_allowlisted is True
    assert item.license_id == "Public Domain"
    assert LicenseGate().evaluate(item) == LicenseDecision.ALLOW


def test_downloadability_alone_does_not_imply_permission():
    provider = InternetArchiveProvider(allowlisted_collections=["approved_collection"])
    item = provider.normalize({
        "identifier": "downloadable", "collection": ["approved_collection"],
        "mediatype": "movies", "title": "Downloadable but unclear",
    })
    assert item.download_url.startswith("https://archive.org/metadata/")
    assert LicenseGate().evaluate(item) == LicenseDecision.MANUAL_REVIEW


def test_internet_archive_revalidates_rights_before_download(tmp_path, monkeypatch):
    provider = InternetArchiveProvider(allowlisted_collections=["approved_collection"])
    item = provider.normalize({
        "identifier": "downloadable", "collection": ["approved_collection"],
        "mediatype": "movies", "title": "Downloadable but unclear",
    })

    class Response:
        content = b"{}"
        def raise_for_status(self): pass
        def json(self):
            return {
                "metadata": {"collection": ["approved_collection"]},
                "files": [{"name": "movie.mp4", "format": "h.264", "size": "10"}],
            }

    monkeypatch.setattr("production.stock_pipeline.requests.get", lambda *args, **kwargs: Response())
    try:
        asyncio.run(provider.download(item, tmp_path / "asset.mp4"))
    except RuntimeError as exc:
        assert str(exc) == "IA_REUSABLE_LICENSE_REQUIRED"
    else:
        raise AssertionError("downloadable archive item without explicit rights must be rejected")


class FixedAnalyzer:
    def analyze(self, source_path, duration_sec, visual_intent, embedding_service=None):
        return SegmentDecision(10, 15, 0.9, [b"frame"], "VISUAL_EMBEDDING_MATCH", "SCENE_DETECTION", 3)


class FixedPreprocessor:
    def prepare(self, source_path, decision, output_path):
        output_path.write_bytes(b"prepared-archive-segment")
        return output_path


def test_long_archive_media_uses_segment_pipeline_and_preserves_credits(tmp_path, monkeypatch):
    provider = LibraryOfCongressProvider()

    async def fake_download(candidate, destination, *, preview=False):
        destination.write_bytes(b"long-archive-video")
        return destination

    monkeypatch.setattr(provider, "download", fake_download)

    stored = {}
    class Storage:
        def put_file(self, ref, path, content_type): stored.update(ref=ref, data=path.read_bytes())
        def presigned_download(self, ref): return f"https://storage/{ref}"
    monkeypatch.setattr("production.artifact_storage.get_artifact_storage", lambda: Storage())

    item = provider.normalize(loc_fixture())
    resolver = FederatedStockResolver(
        [provider], segment_analyzer=FixedAnalyzer(), asset_preprocessor=FixedPreprocessor(),
        segment_intelligence_enabled=True,
    )
    visual_intent = VisualIntent(
        id="archive", scene_id="scene-1", visual_role="evidence",
        description="historic excavation film", search_query_en="historic excavation film",
    )
    storage_ref, media_url = asyncio.run(resolver.materialize_finalist(item, "run", "scene-1", visual_intent))
    assert stored["data"] == b"prepared-archive-segment"
    assert item.duration_sec == 5
    assert item.decision_trace["analysis_mode"] == "SCENE_DETECTION"

    renderer = to_legacy_candidate(item, media_url).model_dump(mode="json")
    assert renderer["provider"] == "pexels_stock"
    assert "segment_start_sec" not in renderer
    manifest = write_credits_manifest("run", [("scene-1", item)], root=tmp_path)
    credit = json.loads(manifest.read_text(encoding="utf-8"))["assets"][0]
    assert credit["provider"] == "loc"
    assert credit["source_url"] == "https://www.loc.gov/item/loc-123/"
    assert credit["local_path"] == storage_ref


def test_archive_provider_flags_default_off_for_existing_channels():
    from production.channel_profile import channel_profile_registry
    for profile_id in ("goc_chiem_nghiem_yuubin", "asinmochii_boni"):
        profile = channel_profile_registry.get_profile(profile_id)
        assert profile.loc_enabled is False
        assert profile.internet_archive_enabled is False
