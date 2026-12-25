# H2-C Guardian Native Overlapped Pipe Transport r1

## Scope

Added `src/xg_platform/windows_overlapped_pipe.py` with a Windows-only ctypes backend (`Win32OverlappedApi`) and `Win32OverlappedPipeTransport`, implementing the existing `PipeTransportApi` read/write contract for byte-mode Named Pipes created/opened with `FILE_FLAG_OVERLAPPED`.

## Implementation

- Every ReadFile/WriteFile operation receives its own manual-reset event and OVERLAPPED structure. The supplied pipe handle is passed directly to each operation; no shared mutable current-handle field exists, so concurrent read/write calls cannot cross-wire handles.
- Immediate completion and `ERROR_IO_PENDING` are handled separately. Pending operations poll the event in short intervals while respecting the caller's timeout and cancellation event.
- Cancellation/deadline calls `CancelIoEx` for the exact OVERLAPPED operation, then waits for completion and observes `GetOverlappedResult` before releasing event/buffer/OVERLAPPED memory. This drain is required to avoid use-after-free while the kernel may still reference the operation structures.
- If completion cannot be observed, the operation, event and buffer are retained in a process-local quarantine rather than freed. This intentionally leaks a small object on an unrecoverable native wait failure instead of risking kernel use-after-free. Such a failure must be treated as a fatal channel/owner error.
- Partial read/write counts are returned to `PipeChannel`, which continues framing under its existing single deadline. Invalid zero/oversized counts fail closed.
- No pipe handle is created, connected, authenticated, disconnected or closed by this transport. It borrows a caller-owned connected handle. The owner must stop new channel calls, wait for in-flight calls to finish, then perform disconnect/CloseHandle. A dedicated synchronized handle-owner/lifecycle layer remains OPEN.

## Tests

- Added seven deterministic fake-backend tests for immediate read/write, pending completion, WAIT_TIMEOUT polling, cancellation, deadline cancellation, completion error, wait failure, supplied-handle binding and argument rejection.
- `tests.test_windows_named_pipe`: 42/42 PASS.
- Python 3.12 compileall `src tests`: PASS.
- Full offline platform unittest: 743 tests / 33.882s / OK / exit 0. Negative CLI output for unsupported payment action is expected rejection evidence, not a test failure.

## Native validation and boundaries

- No real Named Pipe server/client or live ReadFile/WriteFile operation was created in this increment. The ctypes backend is compile/import reviewed and its orchestration is covered by injected fake backend tests; native kernel behavior remains unverified.
- No SCM service registration/start, service SID activation, ACL changes, TPM access, credential access, or production service startup occurred.
- The transport does not implement ConnectNamedPipe overlapped accept, CancelIoEx races against a concurrently closing handle, disconnect/close serialization, peer token authentication, or an end-to-end Guardian/Gateway handshake.
- H2-C remains FAIL / OPEN. This is an implementation increment, not production IPC acceptance.
