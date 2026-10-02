# Asset Intelligence Final Integration Audit

## Scope and phase decision

This is the final integration phase after Phases 1, 1.5, 2, 2.5, 3, 3.5,
4, 5 and 6. It adds no provider, renderer field, UI, dependency or automatic
learning behavior. The audit verifies the implemented pipeline and records
which optional stages may be skipped at runtime.

## End-to-end trace

1. `VisualIntent` is converted to bounded retrieval intents and queries.
2. `ProviderRouter` orders enabled providers; each provider/query failure is
   isolated and reported in diagnostics.
3. Provider adapters normalize candidates without granting usage rights.
4. `LicenseGate` rejects or quarantines unknown, contradictory or restricted
   rights before ranking.
5. Stage A ranks normalized metadata and removes duplicates.
6. Preview frames and visual embeddings refine finalists when the embedding
   engine is active. Otherwise the observable mode is `FALLBACK_LEXICAL`.
7. Evidence classification requires an eligible license, an evidence intent,
   sufficient relevance and an authoritative provider. Generic stock is never
   promoted to exact evidence by similarity alone.
8. Optional VLM verification can reject contradictions but cannot change
   provenance or promote stock to real evidence. Unavailable or failed VLM is
   observable and leaves prior ranking usable.
9. Optional segment intelligence selects and validates a bounded video window.
   Scene detection falls back to uniform windows; decode, trim and probe
   failures make only that finalist ineligible.
10. The global sequence optimizer applies hard rights/evidence constraints and
    bounded diversity/progression scoring across all shots.
11. Materialization tries the selected finalist and then eligible alternatives,
    persists the prepared asset, and exposes only its storage-backed URL.
12. `to_legacy_candidate` converts the internal candidate to the existing
    renderer-facing `AssetCandidate`; `CreditsManifest` retains the true source.
13. Asset Library persistence and feedback snapshots are optional, internal
    and non-blocking. Feedback remains disabled by default and cannot activate
    ranking weights automatically.

## Contract findings

- The renderer/public candidate model is unchanged. Stock from every federated
  provider retains the legacy `pexels_stock` category.
- Actual provider identity is taken from the normalized candidate and retained
  in provenance and Credits; it is not inferred from the legacy category.
- Embeddings, evidence diagnostics, VLM results, segment traces, sequence
  scores, library metadata, feedback and performance fields remain outside the
  renderer candidate schema.
- Editorial diagnostics remain outside the modal renderer payload.

## Rights findings and correction

`LicenseGate` remains the sole automated-use policy. Public Domain, CC0, valid
CC BY, Pexels and Pixabay licenses can be eligible. Unknown rights, CC BY-SA,
GFDL and third-party warnings are not auto-allowed. Internet Archive additionally
requires an explicit collection allowlist and a reusable item license.

The audit found and corrected one policy-order defect: an allowlisted license
label could previously win over explicit `commercial_use_allowed=False` or
`derivatives_allowed=False` metadata. Explicit restrictions now reject first.
CC BY without a non-empty attribution string now requires manual review.

## Failure and performance audit

Deterministic coverage verifies independent search failure for Pexels, Pixabay,
Wikimedia, NASA, Library of Congress and Internet Archive; preview/embedding
fallback; VLM partial failure; scene detector fallback; invalid video windows;
and prepared-output validation. Finalist materialization failures are recorded
and the next eligible candidate is attempted.

Available diagnostics include `resolver_total_ms`, `provider_search_ms`,
`stage_a_ms`, `embedding_ms`, `stage_b_ms`, `bytes_downloaded`,
`candidate_count`, `frames_processed` and `cache_hit_rate`. VLM and segment
latencies are recorded when those stages execute. No benchmark performance or
quality result is claimed without a real run and human ratings. A Phase 2
ranking decision is invalid when `visual_embedding_mode` is
`FALLBACK_LEXICAL`.

## Duplication and deferred work

- Provider adapters normalize; they do not duplicate license policy.
- `global_rerank` is a compatibility entry point that delegates to the Phase 4
  optimizer; legacy scoring does not override V2 after its feature gate.
- Asset Library cache, blind benchmark records and feedback records have
  distinct persistence and decision scopes.
- No future abstraction was activated. VLM, segment intelligence, archive
  providers and feedback remain feature-gated as documented.

## Production validation still required

Run one controlled YuuBin production batch with provider credentials, active
visual embeddings and the intended optional flags. Review the blind export
before looking at resolver mapping, confirm Credits against every selected
asset, inspect misleading-evidence flags, and compare semantic relevance,
fallback ratio, repetition and end-to-end latency. Live upstream API behavior,
FFmpeg on the deployment worker, object storage and concurrent JSON persistence
are outside deterministic unit-test evidence.
