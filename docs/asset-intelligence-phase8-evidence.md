# Phase 8 — Real Evidence Acquisition

## Purpose

Phase 8 collects real benchmark evidence before any supervised production
canary. It does not add ranking logic or providers. Its first gate is a
machine-readable runtime preflight that does not download a model, call an API,
render, publish or expose credential values.

## Mandatory benchmark prerequisites

- Python 3.12, with `open_clip`, `torch` and Pillow importable in the benchmark worker.
- Pexels and Pixabay credentials resolvable by that worker.
- FFmpeg and ffprobe available for the later controlled canary.

Run:

`python scripts/preflight_asset_phase8.py --output reports/asset-phase8/preflight.json`

Only `READY_TO_BENCHMARK` permits the real blind benchmark command. `BLOCKED`
must stop the phase; running in lexical fallback is not an acceptable substitute.

## Current workstation result

The 2026-10-02 preflight is blocked because the current interpreter is Python
3.14 and OpenCLIP, PyTorch, the Pexels key and the Pixabay key are unavailable
to the current process. Pillow, FFmpeg and ffprobe are available. No benchmark,
live canary or publishing action was run.

This observation is environment-specific and must be refreshed on the actual
benchmark worker. It is not evidence about deployed secrets or dependencies.

## Continuation after prerequisites are repaired

1. Re-run preflight on the intended worker.
2. Run the Legacy-vs-V2 benchmark only after `READY_TO_BENCHMARK`.
3. Confirm every row reports `visual_embedding_mode=ACTIVE` and no provider
   errors before distributing the blind packet.
4. Collect human review, then run the Phase 7 readiness gate.
5. A `READY` result permits one supervised, unpublished YuuBin canary. It does
   not authorize automatic publishing.
