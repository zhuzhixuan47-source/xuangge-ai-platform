# H2-C Pipe Parent Close Fence R1

Date: 2026-12-21
Owner: Main engineering line
Status: Offline regression verified; production deployment remains FAIL / OPEN.

## Problem addressed

The shared `PipeResourceBundle` previously tracked active operations, but the operation was removed from `active_operations` as soon as the kernel completion was observed. Event closure and operation acquisition-token release happened afterward. A concurrent Pipe teardown could therefore observe an empty active set in the interval between kernel completion and Event/resource retirement. In addition, checking the active set and registering a new operation were not one atomic lifecycle decision.

## R1 design

- `PipeResourceBundle` now owns a process-local re-entrant lifecycle lock and a monotonic close-request fence.
- `register_operation()` and `request_close()` serialize on the same lock. Once close is requested, all later operations are rejected before creating/submitting native I/O.
- `PartialOperationRetention` is registered as an active Pipe operation before Event creation. This closes the pre-bundle acquisition gap.
- `OverlappedOperationBundle.mark_terminal()` records kernel completion but deliberately keeps the parent Pipe operation lease active. Kernel completion is not the end of the resource lifecycle.
- The active lease is released only after the Event is confirmed closed and the operation acquisition token is released. Quarantine retains both the operation root and the parent Pipe.
- `Win32GatewayHostAdapter.disconnect_pipe()` and `close_pipe()` request the close fence before teardown. If an operation is active, partial, or quarantined, teardown returns false and retains ownership; a later retry can continue after maintenance confirms completion and Event closure.
- `Win32PipeConnection.close_server_handle()` independently applies the same fence and refuses to close while the shared quarantine registry reports unresolved work.
- If a close fence wins a race against `connect_server()` before partial registration, the connection returns to a failed-but-closable state; no Event or kernel I/O was created.

## Verification

- Atomic operation-registration vs close-request race: 40 concurrent rounds; each round proves exactly one safe outcome (operation registered and close denied, or close fence wins and operation rejected).
- Partial-operation retention keeps the parent Pipe active until Event cleanup succeeds.
- Kernel terminal notification alone does not release the active Pipe lease; Event closure and acquisition release are required.
- Gateway adapter regression: close request during an active operation denies disconnect/close, rejects late I/O, then permits teardown only after terminal completion, Event close and token release.
- Connect/close-fence race: connect is rejected before native submission and handle remains closable.
- Focused suites: resource acquisition + connection + transport + Gateway adapter, 73/73 PASS.
- Full offline platform suite: 788 tests expected from current test inventory; see recorded execution output in the project run.
- Python 3.12 compileall: `src`, `tests`, `tools/probes` PASS.

## Scope and limits

This is an in-process Python lifecycle fence for the existing Gateway composition. It does not provide a cross-process mutex, independent Guardian process, authenticated IPC, SCM service lifecycle, Service SID positive token-membership proof, TPM-backed owner generation, or production Gateway/Guardian deployment. No real service was registered or started; no ACL, SCM, TPM, firewall, port, or system configuration was changed. The H2-C program remains FAIL / OPEN.
