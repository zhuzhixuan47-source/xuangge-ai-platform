# H2-C Public Cleanup Retry Lifecycle Fence R2

Date: 2026-12-22

## Scope

This increment closes two deterministic concurrency-coverage gaps identified in the independent R1 review. It does not change production source behavior; the lifecycle fence already exists in GatewayServiceHost.

## Added regression tests

- test_public_retry_fails_fast_during_inflight_launch: creates an existing quarantined record, blocks a second launch while it owns _lifecycle_lock, then invokes public retry_quarantined_cleanup() from an external thread. The call must return (0, 1) without adding any native API call or mutating the quarantined state. After launch is released, normal Host completion drains both records.
- test_public_retry_fails_fast_during_shutdown_cleanup: blocks shutdown inside the termination API after shutdown has published QUARANTINED. An external retry must return (0, 1) without any additional native API call. Releasing shutdown allows the owner to complete cleanup exactly once.

Both tests use threading Events and bounded joins; no sleeps are used to infer lock ownership. The tests exercise the public retry method and verify native API call lists remain unchanged while another lifecycle transaction owns the lock.

## Verification

- Gateway Service Host focused suite: 40/40 PASS.
- Python 3.12 compileall (src, tests, tools/probes): PASS.
- Full offline unittest suite: 853/853 PASS, exit code 0 (33.748s).
- Existing CLI argparse diagnostic for invalid action payment is expected by its test and does not affect the suite result.
- Production source unchanged in this increment.
- Test SHA-256: f88f68e2c5c4009275feaee40daf3d9ec62a4a0d21a8fffc9f9e50005d9848aa

## Limits

- Tests use Fake/injected APIs; they do not establish production Windows, Guardian, or SCM behavior.
- The full suite was run in the current project worktree. This archive contains the target source, target test module, and this report, not the complete dependency tree.
- No service activation, Guardian registration, SCM/ACL/TPM/system configuration change, external tool execution, or trading operation was performed.
- H2-C overall remains FAIL/OPEN pending remaining acceptance and independent review.
