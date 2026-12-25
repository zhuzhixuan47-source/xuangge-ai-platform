# Host-owned Named Pipe lifecycle contract

This document records the offline GatewayServiceHost contract. It is not a production Win32 adapter and does not register or start a Windows service.

## Required order

1. Establish and pin the Gateway service PID and service SID.
2. Create the Worker suspended with its request-bound pipe name and Gateway PID in the child environment.
3. Verify the Worker is suspended; create the kill-on-close Job and assign the Worker process.
4. Create exactly one protected server Pipe handle.
5. Prepare exactly one `Win32PipeConnection` object for that handle while the Worker is still suspended. Preparation allocates connection state but does not call `ConnectNamedPipe`.
6. Resume the Worker.
7. Call `connect_server` on the same connection object retained by the Host.
8. Call `authenticate_gateway_worker_on_pipe` with that exact handle and connection object. This function performs identity/PID checks and the bidirectional challenge handshake; it must not create/connect/disconnect/close resources.
9. Retain the connection object, Pipe handle, Job handle, Worker process/thread handles, Host request ID and handshake request ID in Guardian ownership until lifecycle termination and every close operation are confirmed.

## Cleanup and quarantine

- After termination is confirmed, disconnect the Pipe connection if connected. A disconnect failure leaves the connection and Pipe handle quarantined.
- Only after disconnect is confirmed may the Pipe handle be closed. A handle-close failure leaves the handle quarantined and retries only that operation.
- A connection whose ConnectNamedPipe OVERLAPPED operation remains unresolved must not be disconnected/closed or have its event/OVERLAPPED state discarded. Keep the complete connection object reachable until cancellation/drain is confirmed.
- Guardian snapshots must not expose mutable native connection objects.
- Fake API tests cover ordering, connection/authentication failures, disconnect retry, handle-close retry, and no relaunch during cleanup.

## Current limitations

The GatewayHostApi remains injected. No concrete Win32 Host adapter wires these methods to CreateProcessW/Job Object/Named Pipe APIs yet. All tests are offline Fake API tests. No SCM service, service SID ACL, real named pipe, production Worker, or independent Guardian is activated.
