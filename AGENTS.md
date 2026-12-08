# AGENTS.md

## Architecture Contract

This repository uses a modular monolith monorepo architecture for a multi-platform social video automation system.

Do not introduce microservices, new repositories, or standalone apps unless the user explicitly asks for that architectural change.

Core direction:
- Shared orchestration, scheduling, intent parsing, queueing, database access, approval flow, logging, and render pipeline stay in the core.
- Platform-specific behavior must live behind adapters or platform-specific bot entrypoints.
- TikTok and YouTube must not duplicate core job/render/scheduler logic.

## Module Boundaries

Current runtime also includes `services/control-plane/app` (HTTP commands, authorization and PostgreSQL workflow state), `production/` (video planning/execution contracts and services), and `services/publisher-worker` (platform publication execution). Check actual caller wiring before changing a boundary; this map does not mean all legacy paths have migrated.

- `orchestrator/src/telegram`: Telegram bot entrypoints and thin chat controllers.
- `orchestrator/src/telegram/intentRouter.ts`: natural-language intent parsing.
- `orchestrator/src/queue`: BullMQ queue integration and worker dispatch.
- `orchestrator/src/scheduler`: scheduling and due-job scans.
- `orchestrator/src/services`: external platform/API services and publishing adapters.
- `orchestrator/src/database`: database helpers and repositories.
- `orchestrator/prisma`: schema and migrations.
- `worker`: Python media/render/publish worker.
- `shared`: assets/types/config shared across runtime layers.

## Publisher Rule

All platform publishing must go through a platform adapter/service.

Allowed:
- TikTok publish logic stays in the TikTok publisher/browser automation path.
- YouTube publish logic stays in the YouTube API publisher path.
- Future platforms should add adapters such as Facebook, Instagram, or Threads.

Not allowed:
- Calling TikTok/YouTube APIs directly from bot handlers.
- Rendering video directly inside Telegram bot handlers.
- Duplicating scheduling, approval, or job-state logic per platform.

## Data Model Rule

Use `video_pipeline_jobs` for shared video/render state.
Use `publish_targets` for platform-specific publish state.

These are the legacy shared contracts. Control Plane workflow/render/publication tables coexist with them; inspect models and migrations before choosing the owner. Do not invent a parallel state store. A move to canonical workflow state requires explicit ID/state mapping, migration evidence and one active writer per run.

Do not add platform-specific publish columns directly to `video_pipeline_jobs` unless there is a documented migration reason.

## Bot Rule

Bots are thin controllers:
- parse message
- resolve intent/action
- show preview/confirmation
- enqueue work

Bots must not:
- render video directly
- upload directly
- own platform business logic
- bypass queue or approval flow for publish actions

## Security Rule

Never commit secrets.

Do not commit:
- `.env`
- OAuth refresh tokens
- Telegram bot tokens
- Google API keys
- Chrome profiles/cookies
- generated media outputs

Only document required variables in `.env.example`.

Before committing or pushing, run:

```powershell
powershell -ExecutionPolicy Bypass -File scripts/security-scan.ps1
```

## Required Checks

Before finishing code changes in `orchestrator`, run:

```bash
npx tsc --noEmit
```

If generated runtime code is needed, also run:

```bash
npx tsc
```

For Python worker changes, at minimum run a syntax check on changed Python files.

Run targeted pytest regressions for the changed invariants and affected integration tests. Use the workspace venv; mock paid providers in normal tests. Render integration tests must use a real supported FFmpeg/FFprobe and actual encoded fixtures. Broken/missing dependencies must yield a visible error, never synthetic media metadata or success.

## Production and QC invariants

- A model cannot assign external-verification authority to its own JSON. Retrieval receipts and reviewed source support are separate from schema validation and source extraction.
- Required checks with missing inputs, missing samples or exceptions remain incomplete and require review. Keep their warnings/blockers in the aggregate report. A high partial score cannot clear an incomplete check or a blocker.
- Distinguish pixel inspection, semantic inspection, factual support, editorial review and audience outcomes. Do not describe one as evidence for another.
- Initial execution, retry and resume use the same stage implementation and input/version contract. Completion requires validated persisted output, not just a progress update.
- Stage operations live in `production/pipeline_stages.py` and are committed by the orchestrator. Keep versioned input/output hashes and attempt/revision fencing; a legacy COMPLETED label is not a reusable checkpoint. Do not restore bookkeeping-only retry paths.
- API field exclusion is not a persistence policy: retain private artifact locations in server snapshots while excluding them from API output. Pipeline integration tests use the offline runtime fixture; never let thumbnail/provider fallbacks upload test artifacts externally.
- Keep approval tied to the accepted revision/artifact. Unknown external outcomes are reconciled before retry; never infer public publication from an upload ID alone.
- Remote-render reviews use the locked PostgreSQL render snapshot in the shared review transaction. Persist the decision there before acknowledging it. Local cache/archive failures cannot revoke a committed decision; historical JSON approvals cannot override a newer remote revision or resurrect a cleared review. A remote review requires a durable render receipt.
- Remote enqueue/cancel/editor commands share the run transaction guard and lock current render rows before deciding. Repeated input revision returns the existing execution receipt without clearing its artifact/QC/approval or claiming a new queue job. Failed jobs require explicit operator retry with a new revision; cancelled runs cannot be revived by a stale producer. Check organization before mutation, including cancellation after completion and publication consumers.
- Manual local rendering uses the shared render_handoff/final_qc stage executor with revision fencing and copied tenant context. Do not reintroduce a renderer thread that writes raw status/results independently of stage receipts and QC. The JSON/local thread adapter is still development-only, not a multi-process durable queue.
- Persist the execution intent (canonical selected stages, input fingerprint, organization-bound revision and initiating actor) before dispatch. Resume cannot expand render/retry into the full pipeline. Missing/stale intent or ambiguous interrupted provider stages require explicit review/reconciliation; no automatic paid replay at startup.
- Synchronous pipeline provider/render/QC/probe work uses `production.blocking.run_blocking`. Cancellation of an await does not stop its thread; retain execution ownership until its outcome settles, discard stale results and do not claim refunded/zero cost. In-process ownership uses a nonblocking thread lock because manual render and API tasks can use different event loops. Render subprocesses require a validated deadline.
- Provider credentials require organization scope. Adapters cannot choose keys across tenants or change the target channel implicitly.
- Production Gemini and Creative Planning use the shared budgeted client. Reserve integer micro-USD and concurrency in PostgreSQL before generation; record run/revision/stage/attempt without keys or prompts. Missing/expired policy, unknown models, changed policy or unavailable storage block the paid call. Do not bypass via direct SDK/REST clients or rotate keys to escape an org hold.
- Live Gemini is default-off: `VISIONFLOW_ENABLE_LIVE_GEMINI=1` is an additional execution switch, not user approval or a replacement for organization/budget authorization. Never enable it in a workspace or live environment without the user's explicit paid-call approval. A read-only storyboard cost preview grants no spend permission and is not bound to an input revision; recheck the actual command at dispatch. Financial regression fixtures may enable the switch only with fake SDKs and isolated PostgreSQL schemas.
- Post-dispatch errors or missing usage keep their hold for reconciliation. SDK token counts plus configured prices are estimates, not invoices; do not expire unknown holds into refunds. Operator reconciliation requires ownership, permission, explicit outcome confirmation and an audit note. No default test may call paid providers or mutate cloud billing/entitlements.
- Unknown total costs remain null, including legacy zero defaults. Partial/reference estimates must say their basis; do not substitute a different model's price, assume voice/stock is free, invent output minutes or derive release readiness/operator approval from a benchmark.
- Legacy worker text adapters use `worker.services.guarded_text_provider` and require server-bound organization/actor plus execution receipt before resolving credentials. Do not restore global vault scans, process-wide LLM hydration, environment key fallback, key/model/provider rotation or fabricated creative payloads. Unmapped queue/Telegram jobs and unsupported cloud audio stay visibly unavailable until their authoritative mapping and meter are migrated; a caller-provided organization field is not authorization.
- Review the existing negative cases before changing a gate. Add regression cases for newly discovered failures; preserve evidence of test failures and unresolved environment issues.

## Production tenant boundary

- Mount both Production route prefixes with the shared Control Plane access dependency. A UUID/header selects an organization; verified membership and action permission authorize it.
- Use scoped repository accessors for runs/sources/scenes/embeddings. Persist organization ownership before starting a job; restore it for background/resume/worker execution. Unassigned legacy records are not visible to scoped requests.
- Long-lived adapters resolve credentials at use time. A tenant missing a vault credential cannot inherit a constructor/environment key. Keep mutable libraries, feedback, recommendations and profile overrides scoped too.
- Default model services select providers per operation through `provider_routing`; explicit injection remains supported. Preserve provider events and truthful local fallback. An SDK method returning does not establish live delivery, billing, factual correctness or audience quality.
- Embeddings must bind the actual requested model/dimensions and validate vectors; never store a fallback model's vector under the primary model name. Keep scene segmentation fingerprints separate from analysis witnesses in owning source metadata.
- Private media stays authenticated or receives a short-lived object URL after ownership checks. Validate filesystem containment, including Windows separators; never place a general access token in a media URL.
- Current implementation/evidence and remaining gaps live in `../docs/architecture/18_PRIORITIZED_IMPLEMENTATION_PLAN.md`. Retry bookkeeping is not proof of real stage execution; skipped PostgreSQL/browser/live checks do not establish release readiness.
