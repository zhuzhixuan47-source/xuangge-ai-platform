# H2-C Pipe Close Outcome Unknown Quarantine R1

## Scope

Fix the R11 P1 finding: a native `CloseHandle` call may have taken effect even when the Python wrapper raises before the result is committed to the in-process resource ledger. Such an outcome must never be treated as a definite close failure.

## Change

- `PipeResourceBundle.mark_native_close_unknown()` consumes the active native-close claim and permanently changes the bundle state to `close_outcome_unknown`.
- `begin_native_close()` refuses both `closed` and `close_outcome_unknown` states. No later caller can claim the same numeric HANDLE and issue another `CloseHandle`.
- `Win32PipeConnection.close_server_handle()` now records unknown outcome on any `BaseException`, preserves the bundle, and exposes `close_outcome_unknown` rather than reopening the retry path.
- `Win32GatewayHostAdapter.close_pipe()` applies the same rule to its direct native-close path. The bundle remains in the adapter registry; ordinary retries return false without a second native close.
- A confirmed `CloseHandle(False)` remains a definite failure and keeps the existing retry behavior; only exceptions/unknown outcomes are permanently quarantined.

## Regression evidence

- Connection test simulates the native close side effect, then raises `KeyboardInterrupt`; a second close attempt is rejected and native close count remains exactly one.
- Adapter direct-close test simulates the same post-side-effect exception; bundle remains registered and a subsequent close does not invoke the native close again.
- `test_windows_pipe_connection.py`: 22/22 PASS.
- `test_windows_gateway_host_adapter.py`: 31/31 PASS.
- Cross-entry concurrency regression: connection `close_server_handle()` races adapter `close_pipe()` with and without the connection argument; both variants prove exactly one native close and a closed shared bundle.
- Python 3.12 compileall `src tests tools/probes`: PASS.
- Full offline platform suite after cross-entry coverage: 800 tests / 34.110s / OK / exit 0.

## Limits

This is an in-process fail-closed quarantine. It does not prove whether the native handle was closed, does not reclaim the handle, and does not provide cross-process durable recovery. A `close_outcome_unknown` resource intentionally remains retained for operator/Guardian-level reconciliation. H2-C remains FAIL/OPEN; no Guardian service, SCM, ACL, TPM, credentials, network endpoint, or production IPC configuration was changed.

## Follow-up

- Chat 5 P2 cross-entry race coverage has now been added for `Win32PipeConnection.close_server_handle()` racing `Win32GatewayHostAdapter.close_pipe()`, both with and without passing the connection object; this code-level P2 is closed pending independent audit.
- Independent read-only audit should verify checkpoint integrity, state transition, no retry after unknown outcome, retained adapter ownership, and test evidence.
