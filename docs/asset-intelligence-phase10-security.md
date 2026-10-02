# Phase 10 — Benchmark Security and Release Gate

Phase 10 is a static, deterministic gate for the privileged benchmark workflow.
It prevents later edits from silently broadening execution or credential scope.

The gate requires:

- `workflow_dispatch` as the only trigger and the literal `BENCHMARK`
  confirmation guard;
- repository contents read-only permissions;
- no provider secrets at job scope;
- provider secrets only on the verification, preflight and benchmark steps;
- every external GitHub Action pinned to a 40-character commit SHA;
- no render, consumer or publishing command;
- blind review and private metadata kept in distinct artifacts; and
- no literal object-storage credential in the legacy synchronization script.

Run `python scripts/check_asset_benchmark_workflow.py` before commit. The
general PowerShell security scanner now includes untracked, non-ignored files,
closing the gap where a newly created secret-bearing file could avoid scanning
until it was staged.

This gate cannot rotate credentials already exposed in repository history.
The object-storage access key and secret previously present in current source
must be revoked and replaced in the deployment secret store by an operator.
