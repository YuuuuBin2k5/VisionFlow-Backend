# Phase 7 — Controlled Canary Readiness

## Problem

Phases 1–6 can generate a blind benchmark, preserve resolver mapping and import
human feedback. Before Phase 7 there was no deterministic boundary between
"a report exists" and "the system is safe enough for a controlled production
canary". A lexical fallback, partial review or provider outage could therefore
be mistaken for valid evidence if an operator looked only at output files.

## Decision contract

`scripts/check_asset_canary_readiness.py` reads the completed blind-review CSV
and its private metadata sidecar. It never searches providers, changes ranking
weights, starts a render, approves a video or publishes content.

The result has exactly three states:

- `BLOCKED`: visual embeddings were not active, the Phase 2 benchmark is
  invalid, provider errors exist, resolver mapping is missing, or fewer than
  the required paired top-1 intents have human labels.
- `NOT_READY`: the evidence is valid, but V2 regresses against Legacy or a
  configured rights, misleading-evidence, era, generic-visual or duplicate
  safety threshold fails.
- `READY`: all validity, review coverage, comparative quality and safety gates
  pass. This authorizes only a controlled canary decision; the script itself
  still reports `live_canary_executed=false`.

The default gate requires 20 intents with human-rated rank-1 candidates for
both Legacy and V2. V2 top-1 mean relevance may trail Legacy by at most 0.10;
top-3 usability may not regress. Rights-problem and misleading-evidence rates
must be zero. Selected rank-1 V2 candidates must also have zero wrong-entity
and wrong-action flags; alternate mismatches remain reported as pool metrics.
At least 90% of V2 rank-1 candidates must also receive a human relevance rating
of 2 or 3. Thresholds are serialized into every readiness report.

## Operator sequence

1. Run `scripts/benchmark_asset_resolver_v2.py` with the approved visual
   embedding engine active and all intended provider credentials configured.
2. Confirm metadata says `visual_embedding_mode=ACTIVE`, then give only the
   blind CSV/JSON packet to reviewers. Do not expose the metadata mapping.
3. Complete human ratings and explicit safety flags. Unrated or unmapped rows
   remain excluded; they are never inferred.
4. Run:

   `python scripts/check_asset_canary_readiness.py REVIEW.csv REVIEW.metadata.json --output readiness.json`

5. Exit code `0` means `READY`; exit code `2` means `BLOCKED` or `NOT_READY`.
6. Only after `READY`, run one manually supervised YuuBin video with automatic
   publishing disabled. Verify Credits, selected assets, semantic relevance,
   subtitles, audio, duration and the final rendered file before approval.

## Non-goals

Phase 7 does not add providers, change resolver scoring, enable VLM/feedback,
alter renderer JSON, auto-apply recommendations, launch a canary or publish a
video. Live production quality remains unverified until the operator sequence
is completed with real credentials and human review.

Phase 16 adds a deterministic decision receipt to every gate result. Archive
the output JSON with the reviewed CSV and private metadata; changing either
file or any threshold creates a different `decision_id`.
