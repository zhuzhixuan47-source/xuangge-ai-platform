# H2-C Worker Token Release Commit / Registry Retirement Recovery R1

## Finding
`close_worker_handles()` performed native/thread/stream closure, then called `ResourceAcquisition.release("adapter")`, then removed the Worker from `_workers`. The token implementation commits `_released = True` before returning. If an interruption (for example `KeyboardInterrupt`) occurs after that commit but before the registry pop, the first call propagates with the Worker still registered. A subsequent cleanup call previously attempted `release()` again because it checked only the owner, not the already-committed `released` state. The second release is rejected, so the Worker record could remain stuck even though all native handles and the token were already retired.

## Change
- `close_worker_handles()` now calls `release()` only when the acquisition exists, is still owned by `adapter`, and `released` is false.
- A retry after a release-commit interruption recognizes the already-committed token state, skips duplicate release, and completes `_workers` retirement.
- If an interruption occurs before token release commits, the token remains unreleased and the existing retry path can retry release after the already-closed native resources are recognized as closed.
- No change to native close ordering or the per-worker single-flight lock.

## Regression coverage
- Injected `KeyboardInterrupt` immediately after the original token release commits.
- First call confirms process native handle closed once, token released, Worker record retained due to interruption.
- Second call completes Worker registry retirement without a second token release or second native process-handle close.

## Validation
- Gateway Adapter focused suite: 43/43 PASS.
- Python 3.12 compileall `src tests tools/probes`: PASS.
- Full offline suite: 817 tests PASS, exit 0 (33.140s).

## Limits
The token is an in-memory ownership marker, not a durable transaction log. This repair handles an interruption after the in-memory release commit; it does not provide crash consistency across process termination. Fake token/handle injection is not production Guardian/SCM validation. H2-C remains FAIL/OPEN. No service registration/start or SCM/ACL/firewall/TPM/credential/network/system configuration changes were made.
