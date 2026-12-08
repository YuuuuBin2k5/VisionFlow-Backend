"""Run live legacy-vs-V2 retrieval and export unlabelled JSON/CSV.

Usage:
  python scripts/benchmark_asset_resolver_v2.py --output-dir reports/asset-benchmark

PEXELS_API_KEY and PIXABAY_API_KEY are optional. Missing providers are recorded;
no scores are fabricated. Install/configure the allowlisted OpenCLIP model to
exercise ACTIVE visual embedding mode.
"""
# ruff: noqa: E402
from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import sys

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from production.asset_benchmark import BenchmarkCandidate, BenchmarkIntentResult, BenchmarkReport, export_report
from production.asset_resolver import PexelsStockAdapter
from production.contracts import VisualIntent
from production.stock_pipeline import FederatedStockResolver, OpenClipEmbeddingService, PexelsProvider, PixabayProvider, ResolverBudget


FIXTURES = [
    ("archaeology", "Roman furnace excavation", ["Roman furnace"], ["excavation"], "archaeological site"),
    ("archaeology", "archaeologists uncovering an ancient burial chamber", ["burial chamber"], ["excavating"], "tomb"),
    ("archaeology", "close-up ancient inscription carved in stone", ["stone inscription"], ["examining"], "museum"),
    ("artifact", "macro Roman bronze coin with corrosion", ["Roman bronze coin"], [], "museum"),
    ("artifact", "ancient ceramic vessel fragments on conservation table", ["ceramic fragments"], ["conserving"], "laboratory"),
    ("artifact", "archaeological iron tool under controlled lighting", ["iron tool"], ["documenting"], "archive"),
    ("historical_reconstruction", "ancient bronze casting workshop reconstruction", ["bronze casting workshop"], ["casting"], "historical reconstruction"),
    ("historical_reconstruction", "Roman merchant workshop reconstruction", ["Roman merchant"], ["working"], "ancient workshop"),
    ("historical_reconstruction", "prehistoric community preparing food reconstruction", ["prehistoric community"], ["preparing food"], "settlement"),
    ("science_laboratory", "scientist scanning fossil with X-ray instrument", ["fossil", "X-ray instrument"], ["scanning"], "laboratory"),
    ("science_laboratory", "DNA sample analysis in clean laboratory", ["DNA sample"], ["analyzing"], "laboratory"),
    ("science_laboratory", "geologist measuring a rock core sample", ["rock core"], ["measuring"], "laboratory"),
    ("technology", "robotic arm assembling microchips close-up", ["robotic arm", "microchips"], ["assembling"], "cleanroom"),
    ("technology", "engineer inspecting semiconductor wafer", ["semiconductor wafer"], ["inspecting"], "fabrication laboratory"),
    ("technology", "satellite ground station antennas tracking", ["ground station antennas"], ["tracking"], "technology facility"),
    ("nature_context", "mist moving across ancient mountain valley", ["mountain valley"], ["moving"], "nature"),
    ("nature_context", "river erosion exposing layered geology", ["layered geology"], ["eroding"], "river"),
    ("nature_context", "desert wind moving over archaeological landscape", ["archaeological landscape"], ["moving"], "desert"),
    ("human_payoff", "conservator hands carefully cleaning a small artifact", ["conservator hands", "artifact"], ["cleaning"], "conservation lab"),
    ("human_payoff", "elder craftsperson holding a repaired ceramic bowl", ["craftsperson", "ceramic bowl"], ["holding"], "workshop"),
    ("human_payoff", "researcher recording measurements beside a fossil", ["researcher", "fossil"], ["recording"], "laboratory"),
    ("location_establishing", "wide aerial view of Roman archaeological ruins", ["Roman ruins"], [], "archaeological site"),
    ("location_establishing", "wide establishing shot of a museum archive", ["museum archive"], [], "museum"),
    ("location_establishing", "wide shot of remote geological field camp", ["geological field camp"], [], "remote landscape"),
]
CHECKPOINT_SCHEMA = "asset-benchmark-checkpoint-v1"


def intents():
    return [(category, VisualIntent(
        id=f"bench-{index:02d}", scene_id=f"scene-{index:02d}", description=text,
        search_query_en=text, subjects=subjects, actions=actions, setting=setting,
        shot_preferences=["wide" if category == "location_establishing" else "close-up"],
    )) for index, (category, text, subjects, actions, setting) in enumerate(FIXTURES, 1)]


def checkpoint_identity(embedding, budget: ResolverBudget) -> dict:
    fixture_payload = [
        {"category": category, "intent": intent.model_dump(mode="json")}
        for category, intent in intents()
    ]
    canonical = json.dumps(fixture_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {
        "fixtures_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "providers": ["pexels", "pixabay"],
        "embedding_model_id": str(getattr(embedding, "model_id", "")),
        "embedding_model_revision": str(getattr(embedding, "model_revision", "")),
        "preprocessing_version": str(getattr(embedding, "preprocessing_version", "")),
        "resource_budget": asdict(budget),
    }


def load_checkpoint(
    path: Path,
    *,
    identity: dict,
    expected_intent_ids: list[str],
) -> list[BenchmarkIntentResult]:
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("schema_version") != CHECKPOINT_SCHEMA:
            raise ValueError("schema mismatch")
        if payload.get("identity") != identity:
            raise ValueError("benchmark configuration mismatch")
        rows = [BenchmarkIntentResult.model_validate(row) for row in payload.get("completed_results", [])]
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError(f"Benchmark checkpoint is incompatible: {type(exc).__name__}") from None
    completed_ids = [row.intent_id for row in rows]
    if completed_ids != expected_intent_ids[: len(completed_ids)]:
        raise RuntimeError("Benchmark checkpoint is incompatible: intent prefix mismatch")
    if any(row.errors or row.embedding_mode != "ACTIVE" for row in rows):
        raise RuntimeError("Benchmark checkpoint is incompatible: invalid completed result")
    return rows


def write_checkpoint(path: Path, *, identity: dict, rows: list[BenchmarkIntentResult]) -> None:
    payload = {
        "schema_version": CHECKPOINT_SCHEMA,
        "identity": identity,
        "completed_results": [row.model_dump(mode="json") for row in rows],
    }
    temporary = path.with_suffix(f"{path.suffix}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


async def run(output_dir: Path, checkpoint_path: Path | None = None) -> None:
    legacy = PexelsStockAdapter()
    try:
        embedding = OpenClipEmbeddingService()
        fallback_reason = None
    except ModuleNotFoundError:
        embedding, fallback_reason = None, "MODEL_NOT_INSTALLED"
    except Exception:
        embedding, fallback_reason = None, "MODEL_LOAD_FAILED"
    budget = ResolverBudget.from_env()
    resolver = FederatedStockResolver(
        [PexelsProvider(api_key=legacy.api_key), PixabayProvider()],
        embedding_service=embedding, budget=budget,
        embedding_fallback_reason=fallback_reason,
    )
    benchmark_cases = intents()
    identity = checkpoint_identity(embedding, budget)
    checkpoint_path = checkpoint_path or output_dir / ".benchmark.checkpoint.json"
    rows = load_checkpoint(
        checkpoint_path,
        identity=identity,
        expected_intent_ids=[intent.id for _, intent in benchmark_cases],
    )
    if not checkpoint_path.exists():
        write_checkpoint(checkpoint_path, identity=identity, rows=[])
    for category, intent in benchmark_cases[len(rows):]:
        errors = []
        try:
            old = await legacy.search_stock(intent.search_query_en, limit=3)
        except Exception as exc:
            old, errors = [], [f"legacy:{type(exc).__name__}"]
        new, diagnostics = await resolver.candidates_for_intent(intent)
        retrieval_errors = errors + diagnostics["provider_errors"]
        if retrieval_errors:
            error_kinds = ",".join(sorted(set(retrieval_errors)))
            raise RuntimeError(
                f"Benchmark retrieval blocked for {intent.id}: {error_kinds}"
            )
        legacy_candidates = [BenchmarkCandidate(
            rank=index, provider=item.provenance.get("provider", "pexels"),
            provider_asset_id=item.provenance.get("source_id", item.asset_id),
            source_url=item.provenance.get("original_url"), lexical_score=item.semantic_score,
            quality_score=item.technical_quality_score, final_score=item.composite_score,
            selected=index == 1,
        ) for index, item in enumerate(old[:3], 1)]
        v2_candidates = [BenchmarkCandidate(
            rank=index, provider=item.provider, provider_asset_id=item.provider_asset_id,
            source_url=item.source_url, lexical_score=item.lexical_score,
            visual_similarity=item.visual_similarity, quality_score=item.quality_score,
            final_score=item.final_score, duplicate_penalty=item.duplicate_penalty,
            selected=index == 1,
        ) for index, item in enumerate(new[:3], 1)]
        rows.append(BenchmarkIntentResult(
            intent_id=intent.id, category=category, visual_intent=intent.model_dump(mode="json"),
            legacy_candidates=legacy_candidates, v2_candidates=v2_candidates,
            embedding_mode=diagnostics["visual_embedding_mode"],
            embedding_fallback_reason=diagnostics["embedding_fallback_reason"],
            errors=retrieval_errors,
            performance_diagnostics={key: diagnostics[key] for key in (
                "resolver_total_ms", "provider_search_ms", "stage_a_ms", "embedding_ms",
                "stage_b_ms", "bytes_downloaded", "candidate_count", "frames_processed",
                "cache_hit_rate",
            )},
        ))
        write_checkpoint(checkpoint_path, identity=identity, rows=rows)
    embedding_mode = "ACTIVE" if rows and all(row.embedding_mode == "ACTIVE" for row in rows) else "FALLBACK_LEXICAL"
    report = BenchmarkReport(
        results=rows,
        visual_embedding_mode=embedding_mode,
        phase2_decision_valid=embedding_mode == "ACTIVE",
        validity_note=(
            "Embedding engine ACTIVE for every benchmark intent; actual-frame semantic ranking can be evaluated after human review."
            if embedding_mode == "ACTIVE"
            else "Benchmark is invalid for a Phase 2 decision because FALLBACK_LEXICAL does not evaluate actual-frame semantic ranking."
        ),
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    export_report(report, output_dir / "asset_benchmark.json", output_dir / "asset_benchmark.csv")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path, default=Path("reports/asset-benchmark"))
    parser.add_argument("--checkpoint", type=Path)
    args = parser.parse_args()
    asyncio.run(run(args.output_dir, args.checkpoint))
