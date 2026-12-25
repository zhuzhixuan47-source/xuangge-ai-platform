# H2-C Worker Process Handle Close Unknown-Outcome Quarantine R1

## Finding
The Worker close transaction already quarantined unknown outcomes from `close_thread_handle()` and stdin/stdout stream closure. It did not quarantine the separate `process._handle.Close()` operation. If that close produced its native side effect and then raised `KeyboardInterrupt`/another `BaseException`, the per-worker transaction lock was released by `finally`, but the Worker state had no durable-in-process marker for this close. A later retry could reach the same process handle close again (depending on the handle object's `closed` observation), while the token and Worker registry remained live.

## Change
- `_WorkerState` now records `process_handle_close_outcome_unknown` independently of stream uncertainty.
- The process handle `Close()` call is wrapped so any `BaseException` first marks the outcome unknown and then propagates unchanged.
- Every subsequent close transaction checks process-handle uncertainty before touching any stream/native handle/token/registry and returns `False`, retaining the Worker and acquisition token.
- Existing per-worker single-flight locking, thread-handle unknown handling, stream unknown handling, and token-release commit recovery remain unchanged.

## Regression
A deterministic fake process handle sets its closed side effect and then raises `KeyboardInterrupt`. The test verifies the unknown marker, exactly one close invocation, token and Worker registry retention, and that a subsequent cleanup returns `False` without a second close.

## Validation
- Gateway Adapter focused suite: 44/44 PASS.
- Python 3.12 compileall `src tests tools/probes`: PASS.
- Full offline suite: 818 tests PASS, exit 0 (34.165s).

## Limits
The marker is process-local and conservatively quarantines the entire Worker; it does not prove the underlying Windows HANDLE state or provide crash-persistent recovery. Fake handle injection is not production Guardian/SCM validation. H2-C remains FAIL/OPEN. No service registration/start or SCM/ACL/firewall/TPM/credential/network/system configuration changes were made.
