# Phase 18 — Selected Candidate Usability Floor

Phase 18 changes no resolver scores, ranking, providers, renderer, UI, canary or
publishing behavior. It adds an absolute quality floor for the rank-1 visual
that production would actually select.

## Problem

Mean top-1 relevance can hide a bad tail, and top-3 usability can remain high
because an acceptable alternate exists. Neither metric alone guarantees that
the selected rank-1 candidate is usable often enough. A resolver could match or
beat Legacy averages while still producing several visibly poor selections.

## Contract

A human relevance rating of 2 or 3 counts as usable. Readiness now reports
`top1_usable_rate` and requires:

`minimum_top1_usable_rate = 0.90`

This is an absolute V2 gate independent of the Legacy comparison. A value below
90% produces `V2_TOP1_USABLE_RATE_BELOW_MINIMUM`. Exactly 90% passes this gate,
subject to every other comparative and safety gate.

Because the threshold snapshot and decision semantics changed, readiness
receipts now use `asset-canary-readiness-v4`.

## Boundary

The gate uses real human ratings and does not infer usability. It does not
promote an alternate, change candidate order or automatically launch a canary.
