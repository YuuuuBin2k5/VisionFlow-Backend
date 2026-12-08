# Phase 20 — Resumable Benchmark Evidence Acquisition

Phase 20 changes no resolver score, candidate order, provider set, renderer,
UI, canary or publishing behavior. It addresses one operational failure found
during the first real Phase 19 execution: a late provider quota response could
discard completed actual-frame work and cause retries to consume more quota.

## Contract

After each error-free intent, the benchmark atomically replaces a private
`.benchmark.checkpoint.json` in the run directory. The checkpoint contains raw
Legacy/V2 result rows and is never a reviewer artifact. Resume is accepted only
when all of these values match the current process:

- the complete ordered fixture fingerprint;
- provider set;
- embedding model ID, revision and preprocessing version;
- resolver resource budget; and
- the exact contiguous intent prefix already completed.

A checkpoint containing provider errors, lexical fallback results, reordered
intents, gaps or incompatible configuration fails closed. A run directory
without a compatible checkpoint cannot be reopened. Existing final JSON, CSV
or metadata artifacts are never overwritten.

## Finalization

Partial checkpoints do not produce blind exports, benchmark summaries,
readiness decisions or human ratings. Only after every intent completes with
ACTIVE embeddings and no provider error does the normal exporter create the
blind JSON/CSV and private metadata. The Phase 15 bundle validator then runs;
the checkpoint is deleted only after that validator succeeds.

Provider search metadata is cached in a dedicated Docker volume so API-mandated
cache reuse survives disposable containers. Model caches and provider caches
remain separate from source, renderer payloads and benchmark artifacts.

## Operation

Start a run:

`powershell -ExecutionPolicy Bypass -File scripts/run_asset_benchmark_local.ps1 -OrganizationId <organization-uuid>`

If a provider quota blocks it, wait for the provider to recover and resume the
same evidence run:

`powershell -ExecutionPolicy Bypass -File scripts/run_asset_benchmark_local.ps1 -OrganizationId <organization-uuid> -RunId <run-id>`

Changing fixtures, embedding identity or budget requires a new run ID. Never
copy or edit checkpoint rows to bypass compatibility checks.
