# Phase 11 — Release Candidate Assembly and Change Isolation

Phase 11 does not extend resolver behavior. It defines a safe commit boundary
for the accumulated Asset Intelligence implementation while preserving unrelated
runtime state in the shared working tree.

## Release groups

### A. Asset Intelligence core

Stage the resolver, provider, license, benchmark, sequence, library, feedback,
profile/orchestrator integration, Phase 1–9 tests and documentation, the manual
benchmark workflow and its isolated dependency manifest.

### B. Security remediation

Stage the removal of legacy object-storage literals, the expanded security
scanner, Phase 10 workflow policy checker/tests and security documentation.
The previously exposed object-storage credentials still require operator
rotation outside Git; this commit cannot revoke them.

### Never include

- `logs/render_worker.log`
- `scripts/pilot_production_report.json`
- generated benchmark packets, model caches, media or temporary test outputs

`scripts/check_asset_release_scope.py` reports the current working-tree split.
With `--staged`, excluded runtime files become hard blockers. Run the staged
scope guard, `scripts/security-scan.ps1 -StagedOnly`, workflow policy checker,
focused tests and `git diff --cached --check` before each commit.

## Rollback boundary

Asset Resolver V2 remains profile-gated. Operational rollback is to disable
`asset_resolver_v2` for YuuBin and continue through the legacy resolver while
retaining Credits/feedback artifacts for diagnosis. Code rollback should revert
the core release group independently from the security remediation; restoring
literal credentials is never an acceptable rollback.

## Current state

The working tree is classifiable for a selective release, but nothing is staged,
committed, pushed or deployed by this phase. Phase 9 still requires configured
provider secrets and its first manually confirmed benchmark run.
