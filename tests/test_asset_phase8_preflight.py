from scripts.preflight_asset_phase8 import MANDATORY_CHECKS, evaluate_preflight


def ready_checks():
    return {name: True for name in MANDATORY_CHECKS}


def test_phase8_preflight_blocks_missing_embedding_and_credentials():
    checks = ready_checks()
    checks.update({
        "python_312_runtime": False,
        "open_clip_installed": False,
        "torch_installed": False,
        "pexels_key_configured": False,
        "pixabay_key_configured": False,
    })
    report = evaluate_preflight(checks)
    assert report["status"] == "BLOCKED"
    assert report["blockers"] == [
        "PYTHON_312_RUNTIME", "OPEN_CLIP_INSTALLED", "TORCH_INSTALLED",
        "PEXELS_KEY_CONFIGURED", "PIXABAY_KEY_CONFIGURED",
    ]
    assert report["benchmark_executed"] is False
    assert report["publishing_attempted"] is False


def test_phase8_preflight_only_opens_benchmark_when_every_gate_passes():
    report = evaluate_preflight(ready_checks())
    assert report["status"] == "READY_TO_BENCHMARK"
    assert report["blockers"] == []
    assert report["live_canary_executed"] is False
