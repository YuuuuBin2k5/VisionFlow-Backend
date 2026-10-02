# Phase 12 — Human Review Evidence Integrity

Phase 12 does not change retrieval, ranking, providers, renderer payloads or UI.
It hardens the existing offline readiness gate so malformed human-review data
cannot be silently ignored or counted more than once.

## Problem

The previous importer skipped unknown candidate IDs, malformed ratings and
unmatched rows. Duplicate rows could also enter the metric population. That
made a syntactically accepted CSV weaker evidence than the readiness status
implied.

## Contract

Before any quality comparison, the gate now requires:

- all required review columns;
- unique candidate IDs in private resolver metadata;
- one review row per exported candidate;
- candidate IDs present in the private mapping;
- review and mapping intent IDs to match;
- relevance ratings to be integers from 0 through 3; and
- boolean flags to use an explicit accepted representation.

Invalid rows never contribute to metrics. Any integrity failure produces
`BLOCKED`, even if the remaining rows would otherwise pass quality thresholds.
The report exposes total and valid review-row counts for auditability.

## Operational boundary

This phase does not create ratings, fill blank ratings, produce a benchmark
summary, run a live canary, render or publish. Real provider credentials,
active visual embeddings and actual human review are still required before a
Phase 7 `READY` result has production meaning.
