# Asset Intelligence Architecture

## Current implementation status

- Phase 1 — Federated visual retrieval: implemented and feature-flagged.
- Phase 1.5 — Validation, blind benchmark export and hardening: implemented.
- Phase 2 — Authoritative evidence sourcing: implemented and feature-flagged.
- Phase 2.5 — VLM finalist verification: implemented, feature-flagged and
  disabled by default.
- Phase 3 — Segment-level video intelligence: implemented, feature-flagged and
  disabled by default.
- Phase 3.5 — Historical archive providers: implemented, feature-flagged and
  disabled by default.
- Phase 4 — Whole-video visual sequence optimization: implemented inside Asset
  Resolver V2.
- Phase 5 — Persistent Asset Library: implemented for YuuBin inside Asset
  Resolver V2, using a feature flag and durable small-corpus storage.
- Phase 6 — Human-feedback learning: implemented, feature-flagged and disabled
  by default pending real operator labels.
- Final integration audit — completed; contract, rights, failure isolation,
  diagnostics and downstream renderer/editor compatibility reverified.
- Phase 7 — controlled canary readiness gate: implemented as an offline,
  human-reviewed go/no-go evaluator. It never launches or publishes a canary.
- Phase 8 — real evidence acquisition: preflight implemented and verified in
  the isolated local runtime with active CPU OpenCLIP and both Vault-backed
  provider credentials.
- Phase 9 — reproducible benchmark runtime: implemented as a manual Python 3.12
  workflow isolated from API/render images, pending repository secrets and its
  first real execution.
- Phase 10 — benchmark security and release gate: implemented; trigger, secret
  scope, action pinning, artifact separation and literal-secret invariants are
  enforced offline.
- Phase 11 — release candidate assembly and change isolation: implemented;
  Asset Intelligence/security files are separated from runtime logs and pilot
  output before staging.
- Phase 12 — human-review evidence integrity: implemented; malformed,
  duplicate, unmapped or incomplete ratings fail closed.
- Phase 13 — deterministic integration isolation: implemented; test outcomes
  no longer depend on developer state, credentials or live providers.
- Phase 14 — benchmark chain of custody: implemented with one deterministic
  benchmark ID across blind and private artifacts.
- Phase 15 — pre-distribution bundle gate: implemented; the complete blind and
  private packet is validated before reviewer upload.
- Phase 16 — reproducible readiness receipt: implemented with exact input
  hashes, threshold snapshot and deterministic decision ID.
- Phase 17 — selected-candidate semantic safety: implemented with zero-tolerance
  rank-1 wrong-entity and wrong-action gates.
- Phase 18 — selected-candidate usability floor: implemented with a 90 percent
  minimum rank-1 usability gate.
- Phase 19 — real benchmark execution and evidence handoff: implemented as an
  isolated local Docker runtime with worker-authenticated Vault-to-Docker-secret
  handoff; a real ACTIVE run proved the runtime but was correctly blocked by
  provider rate limits, so human review has not started. GitHub Actions remains
  an optional fallback rather than a production or local-render dependency.
- Phase 20 — resumable benchmark evidence acquisition: implemented with a
  private, configuration-bound, atomic per-intent checkpoint. Provider quota
  failures can resume without converting partial evidence into a reviewer
  packet; final export remains pending an error-free complete run.
- Phase 21 — provider quota intelligence: implemented as redacted operational
  telemetry for Pexels/Pixabay responses. Successful quota headers and later
  429 status are retained per run without URLs, response bodies or credentials.

## Contract boundaries

Public/editorial and renderer-facing provider values remain backward compatible.
The renderer receives the existing `AssetCandidate` shape and the legacy
`pexels_stock` stock category. Actual provider identity and evidence metadata
are retained in internal normalized candidates, provenance and CreditsManifest.

## Phase 2 providers

`WikimediaCommonsProvider` and `NASAMediaProvider` implement the existing
`StockProvider` abstraction. Both are disabled by default and are enabled only
inside Asset Resolver V2 through channel profile flags. Provider failures are
isolated per query and do not invalidate healthy alternatives.

Wikimedia uses Commons file-page and `imageinfo/extmetadata` records. NASA uses
the NASA Image and Video Library search and asset-manifest endpoints. Adapters
normalize metadata but do not decide final usage rights.

## Rights policy

`LicenseGate` is the centralized automated-use policy. Phase 2 automatically
allows Public Domain, CC0 and CC BY, plus the previously supported Pexels and
Pixabay licenses. CC BY-SA, GFDL, third-party warnings and unknown/insufficient
rights require manual review. Explicitly prohibited commercial use or
derivatives are rejected before any license-label allowlist is applied. CC BY
requires non-empty attribution metadata. Missing metadata never defaults to
allow.

Phase 3.5 applies the same gate to historical archives. Library of Congress
rights and access advisories are evaluated per item; provider identity never
implies permission. Internet Archive items must belong to an explicitly
configured collection allowlist and also carry an explicit reusable license.
Download availability alone is not permission.

## Phase 3.5 archive providers

`LibraryOfCongressProvider` normalizes item provenance, creator, date,
collection, format, rights and access advisories from LOC search results.
`InternetArchiveProvider` searches only configured collections, revalidates the
collection from item metadata before download, and selects a bounded reusable
derivative. Both providers are opt-in channel flags and fail independently.

Historical film, map, document and event intents prefer LOC. Internet Archive
is a lower-priority fallback and remains inactive when no collection allowlist
is configured. Long archive footage uses the Phase 3 segment analyzer and
preprocessor before materialization; its original provider and item URL remain
in the internal credits manifest while renderer JSON keeps the legacy shape.

## Phase 4 global visual director

`VisualSequenceOptimizer` uses bounded beam search across the top candidates
for all shots. Rights validity, hard VLM contradictions and unsafe evidence are
hard constraints. The explainable objective retains local relevance, evidence
priority, authority, near-duplicate and semantic repetition penalties,
creator/provider soft penalties, progression and intentional callback signals.

Exact asset reuse is rejected unless the final intent explicitly marks an
`object_callback` and reuses the opening asset. For YuuBin, establishing,
detail/evidence and process progression receives a small preference only when
candidate relevance remains comparable. Provider concentration never acts as
a quota, and strong real evidence is not replaced solely to increase variety.
Per-shot objective components and rationale remain in internal decision traces;
the renderer model is unchanged.

## Phase 5 persistent asset memory

`AssetLibrary` is separate from provider TTL caches. The production-default
small-corpus adapter persists normalized reusable assets as durable JSON under
`.asset_library_storage`; tests can inject an in-memory adapter. Records retain
provider identity, provenance and license snapshot, technical metadata, frame
hashes, embedding plus model/revision/preprocessing versions, evidence fields,
usage count, recent usage and video/scene history.

The resolver searches the library before external providers. A strong eligible
match bypasses provider calls and reuses the existing object-storage reference.
Weak, stale or repetitive matches do not block provider retrieval. Missing
objects, repository errors and persistence failures are observable fallbacks
and do not fail a production run while provider alternatives remain.

Embeddings are compared only when model ID, model revision, preprocessing
version and dimensions match. Incompatible records are skipped rather than
silently compared. Exact `REAL_EVIDENCE` may be reused for an evidence intent;
generic assets receive usage and recent-repeat penalties. Uncertain rights are
marked for revalidation and are not reused without an explicit revalidator.

At implementation time, the configured database connection was unavailable to
the worker audit, while the development corpus contained 25 sources, 126 scenes
and 126 embeddings. The existing repository already offers optional pgvector,
but this scale does not justify adding a new vector schema or dependency for
Asset Library. Brute-force cosine search is deterministic and sufficient until
measured corpus/query volume demonstrates otherwise.

## Phase 6 human-feedback learning

`AssetFeedbackService` extends the existing blind benchmark and pilot-learning
foundations with asset-level, append-only decision records. A record binds the
visual intent, candidate, video/scene, selected/rejected/replaced action, human
rating and explicit error flags to the complete ranking score snapshot and its
model/config versions. Revisions append a new event and preserve raw history.

JSON, CSV and blind benchmark review imports are supported without UI through
`scripts/asset_feedback_cli.py`. Unrated benchmark rows are ignored rather than
invented. Reports aggregate human ratings, usable/replacement rates and error
flags by provider, visual role, content bucket, evidence status, story position
and candidate type.

Offline weight recommendations require a configurable minimum sample count.
They can create a new `PROPOSED` ranking-config version, but never mutate or
activate a historical configuration. YouTube analytics are accepted only as
secondary metadata; attempts to set human ratings or asset-error flags through
analytics are rejected.

Selected-decision snapshots can be recorded from Asset Resolver V2 behind the
`asset_feedback_enabled` channel flag. Feedback persistence failure is reported
in retrieval diagnostics and cannot block rendering. Feedback fields remain
outside renderer/public JSON.

## Evidence safety

Internal candidates track evidence status, evidence authority, license decision
and misleading-evidence risk. Authoritative provider identity alone never makes
an asset `REAL_EVIDENCE`: the asset must pass LicenseGate, match an evidence
intent and meet the relevance floor. General stock remains `CONTEXT_ONLY`.
High-risk generic footage cannot be auto-selected for document/evidence scenes.

For `goc_chiem_nghiem_yuubin`, allowed relevant real evidence receives priority
over slightly stronger generic aesthetics. When none is eligible, diagnostics
record `NO_ELIGIBLE_REAL_EVIDENCE` and the resolver may use a non-high-risk
context candidate.

## Known limitations

- Phase 2.5 uses `VisualVerifier` only after license filtering and Stage-B
  ranking. The optional Gemini adapter emits a schema-validated bounded result;
  it cannot search, change provenance or promote stock to real evidence.
- VLM verification is disabled by default. Missing credentials/dependencies,
  timeouts and partial failures are reported as `VLM_SKIPPED` or
  `VLM_FAILED_PARTIAL`; prior ranking remains usable.
- VLM calls are bounded by top-K, timeout and per-video call budget. High
  misleading-evidence risk is rejected for document/evidence scenes.
- Phase 3 uses lightweight uniform sampling for short footage. Longer footage
  uses optional PySceneDetect behind `SegmentAnalyzer`, with bounded uniform
  temporal windows as the failure/dependency fallback.
- The selected segment is trimmed and validated with FFmpeg/ffprobe before
  storage. Renderer-facing timing starts at zero because the renderer receives
  the prepared clip, while original start/end and score traces remain internal.
- Segment decode, quality, trim or validation failures make that finalist
  ineligible and allow the resolver to try the next candidate.
- NASA API records often lack enough license detail for automatic use; these
  correctly remain manual review unless explicit normalized permissions exist.
- LOC rights statements vary by item and can remain manual review even when a
  downloadable file exists. Internet Archive collection allowlists must be
  curated operationally; the default is empty.
- Archive downloads are capped at 250 MiB and prefer safe derivatives, but
  production operators must still tune timeout and storage budgets for their
  deployment. Search and metadata endpoints remain subject to upstream API
  availability and rate limits.
- Phase 4 uses metadata, frame hashes and compatible embeddings already
  available on candidates. Color/composition similarity and camera-motion
  signals are only considered when cheaply represented by that metadata; no
  new vision dependency is introduced.
- Beam width and candidates per shot are bounded. This is a practical global
  search, not an exhaustive optimizer over every provider result.
- The Phase 5 durable JSON adapter is appropriate for the observed small,
  single-worker corpus. Multi-worker transactional writes will require a
  database-backed `AssetLibrary` implementation before horizontal scaling.
- Rights revalidation is supported as a gate, but no provider-specific live
  revalidation client is added in Phase 5; records requiring it are skipped.
- Phase 6 uses append-only JSONL for the current small/single-worker feedback
  corpus. A transactional repository is required before enabling concurrent
  multi-worker ingestion.
- Phase 6 ships no automatic weight activation and has no real human labels by
  default. Recommendations are not meaningful until reviewers submit enough
  representative production samples.
- Still images are materialized with their real media type through the existing
  asset contract; no renderer redesign is introduced.
- Live API behavior requires production network access and should be validated
  separately from deterministic mocked tests.

## Phase 12 human-review evidence integrity

The offline canary gate treats the blind review CSV and private resolver mapping
as one evidence set. Candidate IDs must be unique and mapped, intent IDs must
match, ratings and flags must be valid, and every exported candidate must have
exactly one usable review row. Invalid or incomplete evidence blocks readiness
instead of being silently discarded. No rating is inferred or repaired, and
these audit fields remain outside renderer payloads.

## Phase 13 deterministic integration isolation

The Phase 4 integration suite runs against fresh temporary source/scene
repositories and explicit test doubles for scene retrieval, stock, thumbnail
and TTS boundaries. This prevents developer JSON state, credentials, network or
upstream availability from changing regression results. Production provider
behavior and the no-fabricated-stock rule are unchanged; the local thematic
catalog is used only as an injected test fixture.

## Phase 14 benchmark evidence chain of custody

Blind JSON, blind CSV and private metadata share a deterministic `benchmark_id`
derived from the schema, embedding validity and canonical private candidate
mapping/ranking snapshot. Packet validation recomputes the fingerprint, and
readiness requires every human-review row to match it. This blocks accidental
cross-run artifact mixing and detects mapping changes before metrics are used.
The fingerprint is not a digital signature or reviewer identity mechanism.

## Phase 15 pre-distribution benchmark bundle gate

The manual benchmark workflow validates private metadata, blind JSON and blind
CSV together before artifact upload. Their benchmark ID, candidate set and
reviewer-visible rows must match exactly; blind files must remain unlabelled and
conform to the explicit public schema. Workflow policy tests require this
three-file invocation so metadata-only validation cannot be reintroduced.

## Phase 16 reproducible readiness decision receipt

Each offline readiness report carries the benchmark ID, exact review and
metadata file SHA-256 values, the threshold snapshot and a deterministic
`decision_id`. Both files are hashed and parsed from the same in-memory bytes.
This makes a saved decision reproducible and auditable without adding automatic
canary execution. The receipt is provenance, not a digital signature.

## Phase 17 semantic mismatch safety gate

Readiness reports wrong-entity and wrong-action rates across reviewed V2
candidates and hard-gates the corresponding rank-1 rates at zero. A semantic
mismatch on the selected candidate produces `NOT_READY`; mismatched alternates
remain diagnostics rather than automatic blockers. The decision receipt
contract advances to `asset-canary-readiness-v3` because the threshold schema
and decision semantics changed.

## Phase 18 selected candidate usability floor

Readiness calculates the share of V2 rank-1 candidates with human relevance
rating 2 or 3 and requires an absolute minimum of 90%. This closes the tail-risk
gap where acceptable averages or top-3 alternates could hide poor selected
visuals. The decision receipt contract advances to
`asset-canary-readiness-v4`.
