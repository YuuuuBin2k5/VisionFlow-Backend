# Phase 9 — Reproducible Benchmark Runtime

Phase 9 isolates the heavy visual-embedding runtime from the API and render
images. A manually confirmed GitHub Actions workflow uses Python 3.12, installs
CPU PyTorch from the official wheel index, installs OpenCLIP from the dedicated
benchmark manifest, verifies Pexels/Pixabay secrets without printing them, then
runs Phase 8 preflight and the blind benchmark.

The workflow fails before artifact export unless embeddings are active, Phase 2
is valid, provider errors are empty and both Legacy/V2 mappings exist. Blind
review files and private resolver metadata are separate artifacts so reviewers
do not learn candidate origin. The private artifact also captures the exact
Python version and `pip freeze` output used by the run, including blocked runs
that progressed far enough to install dependencies.

Phase 14 additionally binds the blind JSON/CSV and private mapping with one
deterministic `benchmark_id`. Preserve that column when returning the completed
review CSV; readiness rejects missing or cross-run identifiers.

Before upload, Phase 15 validates the metadata, blind JSON and blind CSV as one
bundle. A missing row, schema leak, prefilled label or cross-file mismatch stops
the workflow before the reviewer artifact is distributed.

This workflow is manual-only. It does not render, mutate production records,
start a canary, publish media or install Torch/OpenCLIP into the control-plane
container. Model weights are cached only in the ephemeral runner scope.

Repository secrets required on the workflow environment:

- `PEXELS_API_KEY`
- `PIXABAY_API_KEY`

The audit also removed legacy literal object-storage credentials from
`scripts/download_and_sync_audio.py`. The script now requires the existing
`VISIONFLOW_OBJECT_STORE_*` environment contract. Any previously committed
credential must be rotated outside the repository; removing it from current
source does not invalidate an already exposed credential.
