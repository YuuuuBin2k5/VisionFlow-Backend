# Phase 17 — Semantic Mismatch Safety Gate

Phase 17 changes no resolver ranking, provider, renderer, UI, canary or
publishing behavior. It closes a readiness-policy gap using review fields that
already existed in the benchmark schema.

## Problem

Human reviewers could mark `wrong_entity` and `wrong_action`, but the canary
readiness decision did not include either flag. V2 could therefore pass the
explicit safety gates even when its selected rank-1 visual showed the wrong
object or wrong action.

## Contract

Readiness now reports overall wrong-entity and wrong-action rates for the
reviewed V2 candidate pool. It additionally calculates rank-1 rates and applies
two selected-candidate hard gates:

- `max_top1_wrong_entity_rate = 0.0`;
- `max_top1_wrong_action_rate = 0.0`.

A flagged selected candidate makes a valid benchmark `NOT_READY`. A flagged
alternate remains visible in overall metrics but does not alone fail the hard
gate. This preserves useful top-3 diagnostics without treating every rejected
alternative as a production selection failure.

Because the threshold schema and decision logic changed, the Phase 16 receipt
contract is versioned as `asset-canary-readiness-v3`. Existing v2 decision IDs
remain historical evidence and are not presented as equivalent.

## Boundary

This phase consumes real human flags; it never invents semantic judgements.
It does not modify candidate scores, reorder results or authorize automatic
canary execution.
