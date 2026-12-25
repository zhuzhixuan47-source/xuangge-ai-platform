# M-01 Pipe Resource Acquisition r3 ? Audit Remediation

## Scope

This increment addresses the independent Pipe r2 audit findings. It remains an offline/Fake-API implementation candidate, not real Win32 or production readiness evidence.

## Changes

### Write-once identity fields

- PipeResourceBundle and OverlappedOperationBundle now reject reassignment based on field initialization (`name in __dict__`), not on the current value being non-None.
- Their generated acquisition tokens are installed internally with `object.__setattr__` during `__post_init__`, after the dataclass constructor has established the field.
- Added regression coverage for `overlapped=None`, `buffer=None`, and acquisition initialization: later None-to-object or token replacement is rejected.

### Quarantine state and maintenance

- Added explicit `kernel_submitted` evidence to operation bundles. Pending ConnectNamedPipe / ReadFile / WriteFile operations set it when submitted; a confirmed terminal result clears it.
- Quarantine registration no longer overwrites an already observed terminal completion state. The Connection path no longer overwrites terminal evidence before registering an Event CloseHandle failure.
- ResourceQuarantineRegistry now exposes bounded `retry_pending(drain, close_event, max_operations=...)`. It processes a bounded snapshot, performs only one nonblocking completion query per submitted operation, retries Event closure after terminal completion, and only discards/releases after Event close is confirmed.
- Adapter `retry_unresolved_resource_cleanup()` invokes registry maintenance. Connect operations use the connection API; read/write operations use the transport API. Unknown/pending outcomes remain retained. Confirmed cleanup synchronizes registry, parent Pipe active IDs, and unresolved operation references.
- Operations never submitted to the kernel can safely transition to terminal during maintenance before Event-close retry; `kernel_submitted` prevents incorrectly treating a submitted operation as such.

### Pipe partial acquisition and token lifecycle

- Pipe handle creation and bundle adoption failures now use `PartialPipeAcquisitionError` with strong references to a typed acquisition token and bundle/raw handle record.
- A Pipe bundle/token transfer failure followed by confirmed CloseHandle retires the acquisition using its actual current owner; the token cannot remain unreleased and unregistered after the native handle is confirmed closed.
- If CloseHandle is not confirmed, the Pipe bundle and token are retained in a retryable Adapter unresolved record. Retry first adopts/transfers ownership, then closes, then releases only after confirmed close.
- Bundle-construction failure retains a raw handle/API record with its own acquisition token and retries CloseHandle; token release follows confirmed close.
- Duplicate numeric Pipe handle alias remains non-retryable for automatic close (`handle_alias=True`) to avoid closing a handle owned elsewhere.
- If native close succeeds but token release itself fails, a distinct release-only record prevents a second CloseHandle attempt.

## Regression coverage

- None-valued write-once identity fields.
- Registry maintenance: terminal drain, Event close failure, subsequent close retry, no second drain, token release, and parent Pipe set cleanup.
- Adapter maintenance integration for quarantined Connect operations.
- Pipe token transfer failure + confirmed CloseHandle.
- Pipe partial close failure + later retry.
- Pipe bundle-construction failure + structured partial error + later retry.
- Existing duplicate-handle, pending I/O, cancellation, and close-failure regressions.

## Verification

- Windows x64 / Python 3.12.10.
- Full offline unittest suite: 383/383 PASS, 0 failures, 0 errors; `ResourceWarning` and `SyntaxWarning` promoted to errors.
- `compileall -q src tests`: PASS.
- Source check: no module-global `_RETAINED_PENDING_*` lists remain in Pipe connection or transport modules.
- Focused Pipe/Adapter/resource-acquisition tests: 61/61 PASS.

## Remaining limitations ? do not overstate

- Maintenance is caller-driven through `retry_unresolved_resource_cleanup()`; no continuously running maintenance worker or independent Guardian exists.
- The maintenance callbacks make one nonblocking completion query per pass. They do not prove completion when the kernel remains pending or returns unknown errors; such resources remain quarantined.
- PartialPipeAcquisitionError now covers Adapter Pipe-handle/bundle adoption failure paths. Some lower-level Event/OVERLAPPED partial allocation paths still retain typed bundles directly and are not all normalized through this exception contract.
- No Guardian process, durable logical resource ledger, cross-process owner transfer, or crash/restart recovery exists.
- All tests use Fake APIs. No real Win32 CreateNamedPipeW/CreateEventW/ConnectNamedPipe/ReadFile/WriteFile/CancelIoEx/GetOverlappedResult/CloseHandle fault injection was performed.
- No SCM service, service SID runtime, Named Pipe DACL runtime, Guardian crash/restart, or production IPC end-to-end verification was performed.

## Safety boundary

No Windows service or Guardian was installed or started. No real Worker/Job/Pipe/Event was created. No API credentials were read. No ACL, firewall, port, or network exposure was changed. No real model API, Make execution, trading, payment, or funds service was contacted.
