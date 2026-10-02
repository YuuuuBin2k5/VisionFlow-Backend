# Phase 14 — Benchmark Evidence Chain of Custody

Phase 14 changes no resolver, provider, ranking, renderer, UI or publishing
behavior. It binds the blind reviewer packet and private resolver metadata to
the same deterministic benchmark snapshot before readiness metrics are trusted.

## Problem

Candidate IDs identify rows, but the previous artifacts did not identify the
benchmark run as a whole. A review CSV could therefore be paired with metadata
from another run. Overlapping stable candidate IDs could make part of that
mixture look valid even though scores or rankings came from a different packet.

## Contract

Export now derives `benchmark_id` from a canonical representation of:

- benchmark schema version;
- visual embedding mode and Phase 2 validity;
- anonymous candidate ID, intent, resolver, provider asset identity and rank;
- the private score snapshot used for that candidate.

The same ID is written to blind JSON, every blind CSV row and private metadata.
Packet validation recomputes it from metadata. Readiness additionally requires
every review row to carry the same ID as the private sidecar. Missing, mixed or
modified evidence is `BLOCKED` before metrics can authorize a canary.

## Security boundary

`benchmark_id` is a deterministic SHA-256 fingerprint, not a digital signature
and not reviewer authentication. It prevents accidental cross-run mixing and
detects post-export metadata changes. It does not prove who created or reviewed
the files; cryptographic signing would require separate key management and is
outside the current phase.

No rating is generated or repaired. The benchmark still requires active visual
embeddings, error-free live providers and real human review.
