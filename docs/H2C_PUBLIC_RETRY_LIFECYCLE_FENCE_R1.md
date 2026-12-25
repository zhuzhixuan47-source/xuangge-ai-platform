# H2-C Public Cleanup Retry Lifecycle Fence R1

Date: 2026-12-21

## Finding

`retry_quarantined_cleanup()` acquired `_cleanup_lock` but did not acquire `_lifecycle_lock`. A public maintenance caller could therefore enter cleanup after `complete_worker()` committed a record as QUARANTINED but before the completion transaction invoked its own cleanup pass. `_cleanup_lock` prevented simultaneous native closes, but did not serialize the maintenance operation against the lifecycle transaction. This could let the external retry win the cleanup race and make the completion transaction observe a transient busy result rather than owning its cleanup sequence.

## Fix

The public retry entry point now acquires `_lifecycle_lock` non-blockingly before `_cleanup_lock`, always in lifecycle-to-cleanup order. Because `_lifecycle_lock` is an RLock, `complete_worker()` and `shutdown()` can call retry reentrantly while they own the lifecycle transaction. An external retry that overlaps a launch/completion/shutdown transaction fails fast and returns the current quarantined count without entering native cleanup. Existing `_cleanup_lock` nonblocking behavior remains, so concurrent maintenance passes remain serialized.

## Regression coverage

Added `test_public_retry_cannot_race_completion_quarantine_commit` with Events. It pauses the completion owner after QUARANTINED is committed but before its own retry call, then invokes the public retry from another thread. The test verifies the external call returns `(0, 1)` without any API cleanup calls; once released, completion owns cleanup and closes each resource exactly once.

## Verification

- Gateway Service Host focused suite: **36/36 PASS**.
- Python 3.12 `compileall` over `src`, `tests`, and `tools/probes`: **PASS**.
- Full offline unittest suite: **849/849 PASS**, exit code 0 (34.55s).
- Existing CLI argparse diagnostic remains: the test intentionally passes unsupported action `payment`; it does not fail the suite.
- Tests use Fake/injected APIs; this is not production Windows/Guardian/SCM acceptance.

## Scope and remaining limits

Changed `src/xg_platform/gateway_service_host.py` and `tests/test_gateway_service_host.py`. No services were started, no Guardian registration was performed, and no SCM/ACL/TPM/system configuration was changed. Quarantine remains process-local; host-process crash persistence is not implemented. H2-C remains FAIL/OPEN.
