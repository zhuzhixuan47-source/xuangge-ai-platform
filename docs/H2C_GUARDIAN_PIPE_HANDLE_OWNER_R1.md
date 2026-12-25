# H2-C Guardian Pipe Handle Owner r1

## Scope

Added `src/xg_platform/windows_pipe_handle_owner.py` with `PipeHandleOwner`, `OwnedPipeTransport`, `PipeHandleState` and the Windows-only `Win32PipeHandleApi` teardown adapter.

## Ownership and lifecycle contract

- A handle has one owner. The owner validates the exact integer handle and grants bounded I/O leases only while OPEN.
- `OwnedPipeTransport` binds reads/writes to the owner's handle, rejects a caller-supplied different handle before I/O, and combines caller cancellation with owner shutdown cancellation.
- Shutdown transitions OPEN -> CLOSING first, rejects all new I/O leases, signals cancellation, and waits for every active lease to drain before native teardown.
- Server handles call `DisconnectNamedPipe` before `CloseHandle`. Client handles can be configured with `disconnect_required=False` and only close their handle.
- Successful close is idempotent. A drain timeout leaves the handle owned in CLOSING; the caller may wait for outstanding I/O to finish and retry shutdown. The handle is never closed while a lease remains active.
- Disconnect failure or CloseHandle failure moves the owner to QUARANTINED. No automatic retry occurs because the native handle state may be uncertain; no later I/O is accepted and the owner never reports CLOSED.
- `Win32PipeHandleApi` wraps native DisconnectNamedPipe/CloseHandle but its construction performs no pipe operation. The caller must pass the already-connected handle and select server/client disconnect policy correctly.

## Integration

`Win32OverlappedPipeTransport` accepts an optional owner. With an owner, every read/write holds an owner lease for the entire OVERLAPPED operation, including cancellation drain and event cleanup. Owner shutdown signals the shared cancellation fence; the transport cancels the exact operation, drains completion, closes its per-operation event, then releases the lease. Only then can owner teardown disconnect and close the pipe handle.

## Verification

- Named Pipe/owner focused suite: 53/53 PASS.
- Python 3.12 compileall `src tests`: PASS.
- Full offline platform unittest: 754 tests / 33.707s / OK / exit 0. Negative CLI output for unsupported payment action is expected rejection evidence, not a test failure.
- Tests use injected fake API/transport contracts; no real pipe server/client was created and no live native pipe handle was disconnected or closed in this increment.

## Remaining limits

- No production code currently creates a PipeHandleOwner or wires it into Guardian/Gateway service composition.
- Real Windows Named Pipe creation/connect/peer authentication and actual overlapped I/O remain unverified end-to-end.
- No SCM service, Service SID activation, ACL changes, TPM access, credential access, or production service startup occurred.
- H2-C remains FAIL / OPEN; this is a lifecycle ownership increment, not production IPC acceptance.


## Addendum r2 — overlapped server connection acceptance

- `Win32OverlappedApi.begin_connect()` now wraps `ConnectNamedPipe` with a dedicated manual-reset event and OVERLAPPED structure. `ERROR_IO_PENDING` enters the wait/cancel/drain path; `ERROR_PIPE_CONNECTED` is treated as an already-established connection and does not wait on an event that may never be signaled.
- `Win32OverlappedPipeAcceptor.accept()` applies a bounded deadline and caller/owner cancellation, uses the exact server handle for `CancelIoEx` and `GetOverlappedResult`, drains pending completion before event cleanup, and holds a PipeHandleOwner I/O lease until the accept operation and event cleanup finish.
- New eight-case fake backend suite covers immediate connect, client-connected race (`ERROR_PIPE_CONNECTED` contract), pending completion, cancellation/drain, deadline, completion error, owner shutdown while accept is pending, and invalid/mismatched handles.
- Combined Named Pipe/owner/acceptor focused tests: 61/61 PASS. Full offline suite and checkpoint values are recorded in the latest project entry.
- No `CreateNamedPipeW` server instance was created; no real client connected; no native ConnectNamedPipe call was executed. The acceptor requires a pre-created server handle configured with `FILE_FLAG_OVERLAPPED`. Server creation with an explicit verified security descriptor, remote-client rejection, peer authentication, and Guardian/Gateway integration remain OPEN.
