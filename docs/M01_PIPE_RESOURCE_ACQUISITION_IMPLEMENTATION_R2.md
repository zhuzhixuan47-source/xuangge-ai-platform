# M-01 Pipe Resource Acquisition r2 ? Audit Remediation

## Scope

This increment remediates the independently reported Pipe r1 defects. It is an offline/Fake-API implementation candidate only; it is not evidence of real Win32 or production readiness.

## Changes

- `PipeResourceBundle` identity fields (`pipe_handle`, API reference, logical ID, generation, acquisition token) are write-once. `OverlappedOperationBundle` identity fields (parent Pipe, Event handle, OVERLAPPED object, buffer, operation kind/ID, acquisition token) are write-once. Mutable lifecycle state remains changed only through state methods/controlled fields.
- ConnectNamedPipe cancellation now marks terminal state for both CancelIoEx-success drain and ERROR_NOT_FOUND completion races when GetOverlappedResult reports success or ERROR_OPERATION_ABORTED. Confirmed terminal paths close the Event before releasing the operation token and remove the active operation ID. Unknown non-pending completion errors are conservatively quarantined rather than treated as safe to close.
- Pipe creation after native handle acquisition now preserves the bundle/token if ownership transfer fails and CloseHandle is not positively confirmed. If bundle construction itself fails, Adapter quarantine retains the raw handle and API reference. Duplicate numeric Pipe handles are quarantined without closing the ambiguous handle.
- Added `ResourceQuarantineRegistry`, a thread-safe typed registry shared by the Adapter's connection and transport instances. It strongly retains operation bundles, supports per-Pipe snapshots, and refuses removal/release until terminal completion and Event close are both confirmed. The former module-global retained lists were removed.
- Adapter Pipe close now checks the shared registry as well as Pipe active/unresolved operation state.

## Regression coverage

- Immutable Pipe/OVERLAPPED native identity fields.
- ERROR_NOT_FOUND ? success, ERROR_OPERATION_ABORTED, pending, and unknown completion branches.
- Confirmed terminal operation cleanup and active ID removal.
- Quarantine registry owner transfer, strong reference retention, and terminal + Event-close gate before release.
- Pipe owner-transfer failure with CloseHandle failure, plus duplicate-handle alias without close.

## Verification

- Python 3.12.10, Windows x64.
- Full offline unittest suite: 377/377 PASS, 0 failures, 0 errors; `ResourceWarning` and `SyntaxWarning` promoted to errors.
- `compileall -q src tests`: PASS.
- Source check: no module-global `_RETAINED_PENDING_*` lists remain in Pipe connection or transport modules.

## Remaining limitations ? do not overstate

- Registry currently provides typed retention, snapshots, and safe confirmed removal; it does not yet implement an active maintenance worker that retries nonblocking drain, Event close, and reconciles every parent/registry state automatically.
- Some lower-level partial Event/OVERLAPPED acquisition failures are still represented by typed bundles rather than all being normalized through `PartialPipeAcquisitionError`.
- No Guardian process, durable logical resource ledger, cross-process owner transfer, or crash/restart recovery exists.
- All tests use Fake APIs. No real CreateNamedPipeW/CreateEventW/ConnectNamedPipe/ReadFile/WriteFile/CancelIoEx/GetOverlappedResult/CloseHandle fault injection was performed.
- No SCM service, service SID runtime, Named Pipe DACL runtime, Guardian crash/restart, or production IPC end-to-end verification was performed.

## Safety boundary

No Windows service or Guardian was installed or started. No real Worker/Job/Pipe/Event was created. No API credentials were read. No ACL, firewall, port, or network exposure was changed. No real model API, Make execution, trading, payment, or funds service was contacted.
