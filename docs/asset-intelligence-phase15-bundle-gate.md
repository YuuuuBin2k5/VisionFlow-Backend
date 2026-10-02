# Phase 15 — Pre-distribution Benchmark Bundle Gate

Phase 15 changes no resolver, ranking, provider, renderer, UI or publishing
behavior. It validates the complete benchmark bundle before any reviewer
artifact is uploaded.

## Problem

The workflow previously validated only private metadata. Blind JSON or CSV
could be truncated, use a different candidate set, contain prefilled labels or
accidentally expose internal resolver fields while the metadata-only gate still
passed.

## Bundle contract

The workflow now passes private metadata, blind JSON and blind CSV to one
fail-closed validator. Distribution is allowed only when:

- all three artifacts carry the same Phase 14 `benchmark_id`;
- JSON, CSV and private mapping contain exactly the same unique candidate IDs;
- blind JSON and CSV rows agree on intent, category, URL and visual intent;
- blind schemas contain only the explicit reviewer fields;
- summary and human-label state are empty before review; and
- no relevance rating or review flag is prefilled.

The Phase 10 workflow policy also requires the validator command to include all
three artifacts, preventing a later edit from silently returning to
metadata-only validation.

## Boundary

This gate validates packaging and privacy boundaries. It does not assert that a
visual is relevant, produce human ratings, sign artifacts, run a canary, render
or publish. Those decisions remain downstream and evidence-gated.
