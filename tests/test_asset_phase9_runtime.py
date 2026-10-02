from production.asset_benchmark import benchmark_id_for_metadata
from scripts.validate_asset_benchmark_packet import validate_metadata


def packet_metadata(**values):
    metadata = {"schema_version": "asset-benchmark-v1.6", **values}
    metadata["benchmark_id"] = benchmark_id_for_metadata(metadata)
    return metadata


def test_phase9_packet_blocks_fallback_errors_and_incomplete_mapping():
    blockers = validate_metadata(packet_metadata(
        visual_embedding_mode="FALLBACK_LEXICAL",
        phase2_decision_valid=False,
        errors={"intent-1": ["pexels:TimeoutError"]},
        resolver_mapping=[{"resolver": "v2"}],
    ))
    assert blockers == [
        "VISUAL_EMBEDDING_NOT_ACTIVE",
        "PHASE2_DECISION_INVALID",
        "PROVIDER_ERRORS_PRESENT",
        "INCOMPLETE_RESOLVER_MAPPING",
    ]


def test_phase9_packet_accepts_active_complete_error_free_mapping():
    assert validate_metadata(packet_metadata(
        visual_embedding_mode="ACTIVE",
        phase2_decision_valid=True,
        errors={},
        resolver_mapping=[{"resolver": "legacy"}, {"resolver": "v2"}],
    )) == []
