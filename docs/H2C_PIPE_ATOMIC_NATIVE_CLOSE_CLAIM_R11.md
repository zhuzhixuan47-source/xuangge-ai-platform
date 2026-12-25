# H2-C Pipe Atomic Native Close Claim R11

Date: 2026-12-21
Owner: Mainline engineering (chat 11)
Scope: shared PipeResourceBundle close claim, Win32PipeConnection, Gateway adapter and regression tests.

## Finding

R10 prevented a second close after the bundle reached `closed`, but concurrent Gateway close requests could both pass the quiescence check before either native CloseHandle completed. The connection object had its own lock, while the adapter's direct Pipe close path had no lock shared with the connection or another adapter close caller. This left a double-CloseHandle race.

## Changes

- `PipeResourceBundle` now owns `_native_close_in_progress` under its existing lifecycle RLock.
- `begin_native_close()` atomically grants exactly one close attempt only after close fencing and operation/quarantine quiescence. It rejects a second in-flight claimant and already-closed state.
- `finish_native_close(success)` retires the claim; confirmed success records `state="closed"` under the same lock, while failure releases the claim for a later safe retry.
- `Win32PipeConnection.close_server_handle()` and `Win32GatewayHostAdapter.close_pipe()` share this claim, so their close paths cannot concurrently issue CloseHandle for the same bundle.
- Adapter connection path still synchronizes the bundle state after a confirmed close. R10 token retirement retry remains intact and does not repeat native closure.
- Added a deterministic two-thread regression: first caller blocks inside native close, second caller is rejected while claim is held, first then completes; native close count is exactly one and later registry/token retirement completes.

## Verification

- Gateway adapter tests: 29/29 PASS.
- Pipe connection tests: 21/21 PASS.
- Python 3.12 `compileall -q src tests tools/probes`: PASS.
- Full offline platform suite: 791/791 PASS (32.515s).
- Negative CLI `payment` action usage error is expected rejection output from its test.

## Safety and limitations

- The concurrency regression uses Fake API with deterministic thread synchronization. It verifies the shared in-process close claim, not an independent Guardian process.
- `ResourceQuarantineRegistry` and PipeResourceBundle remain process-local. If the process terminates, the Windows kernel closes its process-owned handles; no durable cross-process ownership transfer or recovery proof is provided by this in-memory ledger.
- No Guardian service was registered or started. No SCM, Service SID activation, ACL, firewall, TPM, credentials, network endpoint, or system configuration was changed.
- H2-C remains FAIL/OPEN pending independent Guardian process, authenticated IPC, real service identity/token membership, TPM and production composition work.
