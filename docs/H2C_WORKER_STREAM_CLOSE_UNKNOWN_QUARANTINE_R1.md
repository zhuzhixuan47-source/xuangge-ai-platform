# H2-C Worker Stream Close Unknown-Outcome Quarantine R1

## Finding
`close_worker_handles()` checked `stream.closed` before closing stdin/stdout, but if `stream.close()` performed its underlying close side effect and then raised `RuntimeError`, `OSError`, or `KeyboardInterrupt`, the method could return/raise with the Worker still registered and its acquisition token retained. A later cleanup attempt could call `close()` again against a stream whose underlying OS pipe state was uncertain. The `closed` property is not treated as proof that an exception-free close transaction committed.

## Change
- `_WorkerState` now retains `stream_close_outcome_unknown` by stream name.
- Any `BaseException` from stdin/stdout `close()` marks that stream outcome unknown before propagation.
- Ordinary exceptions continue to produce the adapter's determinate `False` cleanup result; interruption-class exceptions propagate unchanged.
- Future `close_worker_handles()` calls check the unknown marker before touching any stream or native handle and return `False`, retaining the Worker registry and acquisition token. This intentionally quarantines the whole Worker cleanup transaction rather than trying to partially progress after uncertain stream state.
- The per-worker single-flight lock remains in force.

## Regression coverage
- stdin close side-effect then `RuntimeError`: unknown marker set, one close invocation, token and Worker registry retained, later retry blocked.
- stdout close side-effect then `KeyboardInterrupt`: marker set before propagation, one close invocation, token and Worker registry retained, later retry blocked.

## Validation
- Gateway Adapter focused suite: 40/40 PASS.
- Python 3.12 compileall `src tests tools/probes`: PASS.
- Full offline suite: 814 tests PASS, exit 0 (34.262s).

## Limits
Unknown stream state is in-memory quarantine, not a durable record and not proof of the underlying OS pipe's final state. It intentionally trades automatic cleanup for avoiding a potentially unsafe repeated close. Fake stream injection is not production Windows Popen/Guardian/SCM evidence. H2-C remains FAIL/OPEN. No service registration/start or SCM/ACL/firewall/TPM/credential/network/system configuration changes were made.
