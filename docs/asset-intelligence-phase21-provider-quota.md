# Phase 21 — Provider Quota Intelligence

Phase 21 changes no query, candidate score, provider routing, renderer payload,
UI, canary or publishing behavior. It records the provider evidence needed to
distinguish hourly throttling, monthly exhaustion and control-plane failures.

## Telemetry contract

When configured by the isolated benchmark runtime, both Pexels adapters and the
Pixabay adapter atomically update `provider_quota.json` in the private run
directory. Only these values are permitted:

- provider name;
- latest HTTP status;
- observation timestamp;
- `X-Ratelimit-Limit`;
- `X-Ratelimit-Remaining`;
- `X-Ratelimit-Reset`; and
- `Retry-After`.

API keys, authorization headers, request URLs, queries and response bodies are
never serialized. Because Pexels omits quota headers on 429, the recorder keeps
the last successful quota snapshot and updates only the latest status/time.

The file is operational/private evidence. It is not part of the blind reviewer
JSON/CSV, renderer payload or human-rating schema and cannot authorize a canary.

## Current external prerequisite

The local Docker/PostgreSQL/Vault runtime must be healthy before a provider
probe or benchmark resume. On 04 October 2026 Docker Desktop was blocked by an
inaccessible stale `sailor-ingest.sock`; no database reset or VHDX deletion was
performed. Restart Windows or repair Docker Desktop with administrator access,
then resume `phase20-resume-20261003` so the next provider response can populate
the quota snapshot.
