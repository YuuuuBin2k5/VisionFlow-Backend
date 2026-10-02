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


def intents():
    return [(category, VisualIntent(
        id=f"bench-{index:02d}", scene_id=f"scene-{index:02d}", description=text,
        search_query_en=text, subjects=subjects, actions=actions, setting=setting,
        shot_preferences=["wide" if category == "location_establishing" else "close-up"],
    )) for index, (category, text, subjects, actions, setting) in enumerate(FIXTURES, 1)]


async def run(output_dir: Path) -> None:
    legacy = PexelsStockAdapter()
    try:
        embedding = OpenClipEmbeddingService()
        fallback_reason = None
    except ModuleNotFoundError:
        embedding, fallback_reason = None, "MODEL_NOT_INSTALLED"
    except Exception:
        embedding, fallback_reason = None, "MODEL_LOAD_FAILED"
    resolver = FederatedStockResolver(
        [PexelsProvider(api_key=legacy.api_key), PixabayProvider()],
        embedding_service=embedding, budget=ResolverBudget.from_env(),
        embedding_fallback_reason=fallback_reason,
    )
    rows = []
    for category, intent in intents():
        errors = []
        try:
            old = await legacy.search_stock(intent.search_query_en, limit=3)
        except Exception as exc:
            old, errors = [], [f"legacy:{type(exc).__name__}"]
        new, diagnostics = await resolver.candidates_for_intent(intent)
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
            errors=errors + diagnostics["provider_errors"],
            performance_diagnostics={key: diagnostics[key] for key in (
                "resolver_total_ms", "provider_search_ms", "stage_a_ms", "embedding_ms",
                "stage_b_ms", "bytes_downloaded", "candidate_count", "frames_processed",
                "cache_hit_rate",
            )},
        ))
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
    args = parser.parse_args()
    asyncio.run(run(args.output_dir))
