# ToolGateway Worker Pipe Client Bootstrap

## Scope

This increment adds an opt-in Worker-side Named Pipe session bootstrap. It
composes the existing strict session handshake with the existing Win32 client
Pipe opener, PID query, service-token SID verifier, and OVERLAPPED transport.

## Behavior

- Validates the session Pipe name against the fixed platform namespace.
- Opens the client endpoint and validates the expected Gateway PID and pinned
  service SID before accepting the Gateway challenge.
- Completes the one-use request ID / challenge handshake and returns an owned
  `WorkerPipeSession`.
- The returned session owns the client Pipe handle. A successful caller must
  close it after its protocol work is complete.
- If authentication fails, the client handle is closed. If close cannot be
  confirmed, the handle is retained on the API adapter and an error is raised.

## Verification

- Four focused tests cover a complete fake duplex handshake, Gateway PID
  mismatch, missing service SID, and failed handle close.
- Full platform test suite: 313 tests passed.
- Python 3.12 compileall passed.

## Explicit non-claims / remaining work

This is a reusable client bootstrap, not production execution-chain integration.
The existing `_tool_worker_entry.py` does not yet invoke it, and
`IsolatedWorkerExecutor.execute()` does not yet receive a protected Pipe name,
expected Gateway PID, or service SID. The Gateway Service Host still uses its
injected adapter contract. No real service identity, real Named Pipe, DACL,
SCM Guardian, cross-process Job ownership, or crash-recovery behavior was
exercised in this increment.

Do not enable this bootstrap from an ordinary user-mode Gateway. It must only
be invoked by a Worker created by the pinned Gateway service identity and
paired with the matching per-request protected server endpoint.

## Gateway-side bootstrap added in the same increment

The module now also exposes `accept_gateway_worker_session()`. It creates a
per-session server Pipe through the existing protected-SDDL API, waits through
the existing bounded `Win32PipeConnection`, and performs the matching
PID-bound one-use handshake before returning an owned `GatewayPipeSession`.
The session close path disconnects the server endpoint before closing its
handle. If setup/authentication cleanup cannot be confirmed, the adapter
retains the Pipe/connection references and raises an error.

The expanded six focused tests cover the Worker and Gateway bootstraps,
including a complete fake duplex exchange, wrong Gateway PID, wrong Worker
PID, missing/mismatched service SID, and unconfirmed client-handle close.
The full platform suite is now 315/315 PASS; compileall passes.

This remains a composition adapter only. It has not been wired into
`GatewayServiceHost.launch_worker()` or `_tool_worker_entry.py`, and no real
Windows Service, service token, Named Pipe instance, or DACL was exercised.

The Gateway bootstrap also performs a local process-token check against the
pinned service SID before creating the server Pipe. A user-mode process cannot
use the helper merely by supplying a service SID string. This is covered by a
negative test that verifies no Pipe is created when the Gateway token lacks the
service SID.
