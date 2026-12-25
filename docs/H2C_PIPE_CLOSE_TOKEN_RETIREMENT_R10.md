# H2-C Pipe Native Close / Acquisition Retirement Retry R10

Date: 2026-12-21
Owner: Mainline engineering (chat 11)
Scope: `windows_pipe_connection.py`, `windows_gateway_host_adapter.py`, and focused regression tests.

## Finding

A confirmed native Pipe `CloseHandle` is an irreversible commit point. The previous close path could successfully close the native handle and mark the bundle closed, then fail while retiring the `ResourceAcquisition` token. On retry, the connection object rejected the already-closed state, or the adapter could issue another native close when it had no connection object. This could strand a live ownership token after native closure and make cleanup retry impossible or unsafe.

## Changes

- `Win32PipeConnection.close_server_handle()` is idempotent after confirmed native closure. It never calls native `CloseHandle` again once its state is `closed`.
- When the Pipe acquisition is still owned by the connection, token retirement is attempted after the native-close commit. If token retirement raises, the state remains `closed`; a later call retries only token retirement.
- When the token belongs to the Gateway adapter, the connection does not release another component's token. The adapter remains responsible for its own token.
- `Win32GatewayHostAdapter.close_pipe()` checks the bundle's confirmed `closed` state and skips native close on retry, then retries token retirement and registry removal.
- Added fault-injection tests for one-shot token-release failure on both standalone connection ownership and adapter-owned Pipe cleanup.

## Verification

- `test_windows_pipe_connection.py`: 21/21 PASS.
- `test_windows_gateway_host_adapter.py`: 28/28 PASS.
- Python 3.12 `compileall -q src tests tools/probes`: PASS.
- Full offline platform suite: 790/790 PASS (33.629s).

The negative CLI test intentionally prints an unsupported `payment` action usage error and passes by confirming rejection.

## Safety and limitations

- Tests use Fake APIs and fault injection for the token-retirement failure. This does not claim that Windows `CloseHandle` can be rolled back; the design explicitly treats confirmed closure as irreversible.
- No Guardian service was registered or started. No SCM, Service SID activation, ACL, firewall, TPM, credentials, network endpoint, or system configuration was changed.
- No production worker/Guardian service or live transaction was started. This does not prove cross-process recovery after process termination; the current quarantine/ownership registry remains process-local.
- H2-C remains FAIL/OPEN pending the previously documented independent Guardian process, authenticated IPC, real service identity/token membership, TPM and production composition work.
