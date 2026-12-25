# Win32 Gateway Host Adapter — offline integration contract

## Scope

`xg_platform.windows_gateway_host_adapter.Win32GatewayHostAdapter` maps the injected `GatewayHostApi` contract onto the existing suspended-process launcher, Job Object wrapper, protected Named Pipe API, OVERLAPPED connection, service identity checks, and Worker bootstrap. Importing the module performs no Win32 calls. The constructor defaults `allow_process_creation=False`; process creation requires an explicit opt-in and the Host still requires the current process token to contain the pinned `NT SERVICE\XGPlatformGateway` SID.

No Service Control Manager registration/start, service account creation, ACL mutation, firewall/port change, external network exposure, production Handler registration, real API credential access, Make activation, or trading is performed by this adapter.

## Worker lifecycle

1. `create_worker_suspended` accepts only a Handler ID in `STATIC_HANDLER_REGISTRY`, uses the fixed `_tool_worker_entry.py`, `-I -S`, and a minimal environment plus the request-bound Pipe name and Gateway PID. The service SID and secrets are not passed in environment variables.
2. The returned native process/thread handles are validated and retained by PID. `verify_worker_suspended` confirms the launcher still owns the primary thread handle from `CREATE_SUSPENDED`.
3. A kill-on-close `_WindowsJob` is created and assigned before resume. The Job wrapper now exposes narrow `assign_handle`, `terminate`, `active_processes`, and `close_handle_confirmed` methods for the Host adapter; existing `IsolatedWorkerExecutor` behavior remains available.
4. Host creates one service-SID-protected Pipe, prepares one `Win32PipeConnection`, resumes the Worker, connects that same connection, and calls `authenticate_gateway_worker_on_pipe` with the same handle/connection.
5. Only after successful peer authentication does the adapter serialize the allowlisted Handler arguments to the inherited stdin channel. The Worker closes its client Pipe session after its Handler returns. Adapter starts a bounded-output reader immediately so a Worker cannot block forever on a full stdout pipe.
6. `wait_worker_result` waits for stdout EOF and process exit, enforces the output byte/character limits, and accepts only the strict success/failure response schemas.
7. `GatewayServiceHost.complete_worker` claims a RUNNING record as COMPLETING, waits for the result, verifies Job active-process count is zero (terminating if necessary), and moves the record into cleanup. Pipe disconnect, Pipe handle close, Job close, and process/thread/stream close are independently confirmed. Unresolved resources remain QUARANTINED for maintenance retry.

## Fake API evidence

`tests/test_windows_gateway_host_adapter.py` verifies process creation remains disabled by default, fixed bootstrap environment, static Handler restriction, Job assignment, single Pipe/connection identity, handshake-before-payload ordering, bounded stdout drain/result parsing, and cleanup mapping. `tests/test_gateway_service_host.py` verifies normal completion, timeout cleanup, and retry after cleanup failure.

## Not yet production-verified

- This adapter has only been exercised with injected Fake APIs in this phase. No real `CreateProcessW`, Job Object, `CreateNamedPipeW`, `ConnectNamedPipe`, service SID token, or duplex handshake has been invoked by these tests.
- `verify_worker_suspended` relies on the launcher’s successful `CREATE_SUSPENDED` return and retained primary thread handle; there is no independent kernel suspend-count query.
- The Host process must itself be started by a separately reviewed Windows service under the pinned service SID. No SCM service exists or is activated by this work.
- The adapter does not provide an independent Guardian process. If the Gateway host process crashes, Job `KILL_ON_JOB_CLOSE` is the current fallback; cross-process Job handle ownership and crash recovery still need separate service-host validation.
- W-04 remains FAIL until the independent Guardian / OS-confirmed termination supervision gap is closed. W-13 still requires the independent audit chat. W-14 remains FAIL / NOT CLOSED until concrete Win32 APIs and service identity are validated in a controlled Windows service environment and independently audited.
