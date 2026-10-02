# Phase 13 — Deterministic Integration Isolation

Phase 13 changes no production resolver, provider, renderer, UI or publishing
behavior. It makes the legacy Phase 4 integration suite a trustworthy release
gate by isolating stateful and networked boundaries.

## Problem

The suite reused global production singletons backed by the developer JSON
repositories. Persisted scenes from earlier runs could win ranking and make
source-priority tests fail. Other tests implicitly depended on live Pexels,
thumbnail and Edge TTS behavior, so results varied with credentials, network
and upstream availability.

## Isolation contract

Every test now receives:

- fresh temporary source and scene repositories;
- an empty deterministic scene-search boundary;
- an explicit vetted stock fixture instead of a live provider call;
- thumbnail generation disabled at the external boundary; and
- the existing deterministic mock TTS provider enabled through its test flag.

The original singleton repositories and environment are restored after every
test. Temporary storage is deleted only after those references are restored.
No developer media, provider cache or production record is cleared or mutated.

## Scope

This phase repairs verification quality only. It does not reintroduce fabricated
stock as a runtime fallback: the thematic catalog is injected solely as a test
fixture. Live provider behavior remains covered by explicit adapter tests.
