# Phase 19 — Real Benchmark Execution and Evidence Handoff

Phase 19 is an operational evidence phase. It changes no resolver score,
provider, renderer payload, UI, canary or publishing behavior. Its primary
runtime is an isolated local Docker container using Python 3.12 and CPU
OpenCLIP. GitHub Actions remains an optional fallback, not a prerequisite.

## Why this phase exists

Phases 7–18 make benchmark evidence reproducible, blind, complete and
fail-closed. They do not supply provider credentials, run GitHub Actions,
produce human ratings or prove production quality. Adding more ranking logic
before collecting that evidence would optimize against assumptions rather
than measured failures.

## Local Docker boundary

`scripts/run_asset_benchmark_local.ps1` resolves both provider keys from the
organization Vault through the existing worker-only API. It exchanges the
configured worker client credential for a short-lived token; provider values
never appear in PowerShell, command arguments or logs. The helper writes them
to a per-run temporary directory whose ACL is restricted to the current Windows
user, and Compose exposes those files as mounted Docker secrets. The container
entrypoint reads them only into the benchmark process. They are not written to
the image, Compose environment, command line or report directory. The temporary
files and directory are removed when the launcher exits, including failure.

The container is read-only apart from a bounded temporary filesystem, two
model-cache volumes, one provider-cache volume and `reports/asset-phase19`. It runs as a non-root user,
drops Linux capabilities, publishes no port and has no production database,
renderer or publisher integration. A new run uses a new output directory. An
incomplete run can only reopen that directory through the Phase 20 private
checkpoint contract; completed benchmark artifacts are immutable.

Run from the backend repository:

`powershell -ExecutionPolicy Bypass -File scripts/run_asset_benchmark_local.ps1 -OrganizationId <organization-uuid>`

Resume a quota-blocked run with the exact run ID printed by the failed command:

`powershell -ExecutionPolicy Bypass -File scripts/run_asset_benchmark_local.ps1 -OrganizationId <organization-uuid> -RunId <run-id>`

The first build downloads the CPU embedding runtime and can be slow. Later
runs reuse Docker layers plus Hugging Face and Torch cache volumes.

## Credential boundaries

VisionFlow API Key Vault credentials and GitHub Actions repository secrets are
separate security scopes:

- Vault records named `pexels` and `pixabay` serve the production/control-plane
  and authorized worker runtime.
- Local Docker receives `PEXELS_API_KEY` and `PIXABAY_API_KEY` from the trusted
  worker-only Vault resolution boundary. If GitHub Actions is used as a fallback, it requires
  repository secrets with those exact names.

Adding a key to one scope does not populate the other. Secrets must never be
copied into source files, workflow inputs, logs or benchmark artifacts.

## Entry criteria

All of the following are required before dispatch:

1. Docker Desktop is healthy and has outbound HTTPS access.
2. Both provider keys are active in the organization Vault and the local worker
   OAuth client can resolve them.
3. The local Compose policy and benchmark regression tests pass.
4. The run uses the committed benchmark dependency manifest; no dependency is
   installed into the API, renderer or production worker image.

## Execution contract

The container must stop unless Phase 8 reports `READY_TO_BENCHMARK`. A usable
run must then satisfy all of these conditions:

- `visual_embedding_mode` is `ACTIVE` for the complete packet;
- `phase2_decision_valid` is true;
- provider errors are empty;
- Legacy and V2 candidate mappings are both present;
- the Phase 15 bundle validator accepts the blind JSON, blind CSV and private
  metadata as one evidence set; and
- the blind reviewer artifact contains no resolver identity or prefilled
  ratings.

The private mapping must not be given to reviewers. Reviewers complete every
candidate rating and safety flag, including `misleading_evidence`. No rating,
flag or summary is inferred by automation.

## Exit criteria

Phase 19 is complete only when:

1. the real workflow run succeeds;
2. the completed blind-review CSV and matching private metadata pass the Phase
   7 readiness command;
3. the readiness report and its `decision_id` are archived with the exact
   input files; and
4. the report status is recorded honestly as `READY`, `NOT_READY` or
   `BLOCKED`.

Only `READY` permits one manually supervised YuuBin canary with automatic
publishing disabled. It does not authorize a general rollout.

## Current execution state

The production API Key Vault has been populated by the operator and worker
OAuth/Vault resolution is verified. The local Python 3.12 container, CPU
OpenCLIP and both providers have executed against real inputs. The first full
ACTIVE run was blocked by provider-rate errors, and a later probe confirmed a
hard Pexels 429 without reset headers. Phase 20 therefore preserves only
validated per-intent progress until quota recovers. No human score, readiness
summary, canary or publication is claimed until the complete packet passes
validation.
