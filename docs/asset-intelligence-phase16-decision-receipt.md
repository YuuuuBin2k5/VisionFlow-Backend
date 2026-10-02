# Phase 16 — Reproducible Readiness Decision Receipt

Phase 16 changes no resolver, ranking, renderer, UI, canary or publishing
behavior. It makes every offline readiness result traceable to the exact files
and threshold policy used to produce it.

## Problem

The readiness report already contained metrics and thresholds, but a saved
`READY`, `NOT_READY` or `BLOCKED` JSON did not prove which review CSV and
private metadata file were evaluated. Re-running with changed labels or a
different threshold policy could therefore produce another result without an
explicit evidence identity.

## Receipt contract

Every readiness report now includes:

- `decision_contract_version`;
- the Phase 14 `benchmark_id`;
- SHA-256 of the exact review CSV bytes;
- SHA-256 of the exact private metadata bytes; and
- `decision_id`, derived from the contract version, benchmark ID, both file
  hashes and the complete threshold snapshot.

The files are read into memory once, hashed and parsed from the same bytes to
avoid a check/use race. There is no timestamp in the identity, so identical
inputs and policy reproduce the same receipt.

## Boundary

Raw-byte hashing intentionally treats newline, encoding or formatting changes
as a different input file even when parsed values are equivalent. The receipt
is not a digital signature and does not authenticate the reviewer. It records
provenance only and never launches a canary automatically.
