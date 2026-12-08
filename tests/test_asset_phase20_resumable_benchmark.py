from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from production.asset_benchmark import BenchmarkIntentResult
from production.stock_pipeline import ResolverBudget


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "scripts" / "benchmark_asset_resolver_v2.py"
ENTRYPOINT = ROOT / "deploy" / "asset-benchmark" / "run-benchmark.sh"
LAUNCHER = ROOT / "scripts" / "run_asset_benchmark_local.ps1"
SPEC = importlib.util.spec_from_file_location("phase20_benchmark", MODULE_PATH)
assert SPEC and SPEC.loader
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


class _Embedding:
    model_id = "test-model"
    model_revision = "revision-1"
    preprocessing_version = "preprocessing-1"


def _row(intent_id: str, *, errors: list[str] | None = None) -> BenchmarkIntentResult:
    return BenchmarkIntentResult(
        intent_id=intent_id,
        category="archaeology",
        visual_intent={"id": intent_id},
        embedding_mode="ACTIVE",
        errors=errors or [],
    )


def test_checkpoint_round_trip_is_atomic_and_prefix_ordered(tmp_path):
    checkpoint = tmp_path / ".benchmark.checkpoint.json"
    identity = module.checkpoint_identity(_Embedding(), ResolverBudget())
    rows = [_row("bench-01"), _row("bench-02")]

    module.write_checkpoint(checkpoint, identity=identity, rows=rows)
    restored = module.load_checkpoint(
        checkpoint,
        identity=identity,
        expected_intent_ids=["bench-01", "bench-02", "bench-03"],
    )

    assert [row.intent_id for row in restored] == ["bench-01", "bench-02"]
    assert not checkpoint.with_suffix(".json.tmp").exists()


def test_empty_checkpoint_is_a_valid_resumable_run_boundary(tmp_path):
    checkpoint = tmp_path / ".benchmark.checkpoint.json"
    identity = module.checkpoint_identity(_Embedding(), ResolverBudget())

    module.write_checkpoint(checkpoint, identity=identity, rows=[])

    assert module.load_checkpoint(
        checkpoint,
        identity=identity,
        expected_intent_ids=["bench-01"],
    ) == []


def test_checkpoint_rejects_configuration_drift(tmp_path):
    checkpoint = tmp_path / ".benchmark.checkpoint.json"
    identity = module.checkpoint_identity(_Embedding(), ResolverBudget())
    module.write_checkpoint(checkpoint, identity=identity, rows=[_row("bench-01")])

    changed = {**identity, "embedding_model_revision": "revision-2"}
    with pytest.raises(RuntimeError, match="incompatible"):
        module.load_checkpoint(
            checkpoint,
            identity=changed,
            expected_intent_ids=["bench-01"],
        )


def test_checkpoint_rejects_gaps_and_provider_errors(tmp_path):
    checkpoint = tmp_path / ".benchmark.checkpoint.json"
    identity = module.checkpoint_identity(_Embedding(), ResolverBudget())
    module.write_checkpoint(checkpoint, identity=identity, rows=[_row("bench-02")])
    with pytest.raises(RuntimeError, match="prefix mismatch"):
        module.load_checkpoint(
            checkpoint,
            identity=identity,
            expected_intent_ids=["bench-01", "bench-02"],
        )

    module.write_checkpoint(
        checkpoint,
        identity=identity,
        rows=[_row("bench-01", errors=["pexels:RuntimeError"])],
    )
    with pytest.raises(RuntimeError, match="invalid completed result"):
        module.load_checkpoint(
            checkpoint,
            identity=identity,
            expected_intent_ids=["bench-01"],
        )


def test_runtime_resumes_only_private_incomplete_run_and_cleans_checkpoint_after_validation():
    entrypoint = ENTRYPOINT.read_text(encoding="utf-8")
    launcher = LAUNCHER.read_text(encoding="utf-8")

    assert "Refusing to resume without a compatible checkpoint" in entrypoint
    assert "Refusing to overwrite a completed benchmark artifact" in entrypoint
    assert entrypoint.index("validate_asset_benchmark_packet.py") < entrypoint.index('rm -f "$checkpoint"')
    assert '[string]$RunId' in launcher
    assert "Running/resuming benchmark" in launcher
    assert "^[A-Za-z0-9._-]+$" in launcher
