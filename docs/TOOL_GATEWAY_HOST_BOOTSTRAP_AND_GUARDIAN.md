# ToolGateway Host Bootstrap and Guardian Resource State

## Scope

This increment tightens the offline Gateway Service Host contract. It does not
install a Windows service, provide a concrete production Host API adapter, or
automatically enable Named Pipe IPC in the existing isolated executor.

## Single-request Worker bootstrap

- `WorkerBootstrap` binds the Host request UUID to one fixed-namespace Pipe name,
  Gateway PID, and pinned Gateway service SID.
- Its environment projection contains only `XG_WORKER_PIPE_NAME` and
  `XG_GATEWAY_PID`; no approval token, secret, handler payload, or capability is
  placed in the child environment.
- `GatewayHostApi.create_worker_suspended()` receives this immutable bootstrap
  object. The concrete adapter must merge the two environment values into the
  explicitly constructed child environment before `CREATE_SUSPENDED`.
- `create_session_pipe()` receives the exact same Pipe name. Peer authentication
  receives that name and the exact created Worker/Gateway identities.
- `GuardianRecord` retains the Host request ID, Pipe name, process/job/pipe
  ownership and the distinct one-use handshake request ID returned by the
  session handshake.

## Worker entry opt-in

`_tool_worker_entry.py` has an optional environment bootstrap. If neither
rendezvous variable exists, current stdin/stdout Worker protocol is unchanged.
If only one exists or the PID/name is malformed, the Worker exits fail-closed.
When both exist, the Worker resolves `NT SERVICE\\XGPlatformGateway` locally
through the pinned `ServiceIdentity`, checks the actual server PID and service
SID through the existing client handshake, and holds the authenticated Pipe
session for the Handler lifetime. The existing `IsolatedWorkerExecutor` still
passes only its original minimal environment, so this path is not active there.

## Quarantine resource accounting

`GuardianRecord` now tracks termination confirmation, Pipe handle closure, Job
handle closure, and Worker process/thread handle closure independently. A
confirmed close zeros only that resource's handle or marks its closure state.
Later maintenance retries only resources that remain unresolved; it does not
re-close handles already confirmed closed. No cleanup is attempted before
process termination is confirmed. A record is removed only after termination
and every owned OS resource has been confirmed released.

## Verification

- Gateway Host focused tests: 15/15 PASS.
- Worker entry bootstrap tests: 3/3 PASS.
- Worker/Gateway Pipe bootstrap tests: 7/7 PASS.
- Full suite and independent checkpoint verification are recorded in the
  current Notion execution log after final run.

## Remaining blockers

- No concrete production `GatewayHostApi` adapter yet passes the bootstrap
  environment into `create_suspended_worker_process()` or binds
  `accept_gateway_worker_session()` to the Host-owned Pipe handle.
- The current `IsolatedWorkerExecutor` is not wired to this Host lifecycle.
- No real `NT SERVICE\\XGPlatformGateway` service token, service SID DACL,
  Named Pipe server/client, SCM Guardian, or cross-process Job handle ownership
  has been exercised.
- W-14 remains FAIL / NOT CLOSED; W-04 remains FAIL; W-13 awaits independent
  audit re-verification.

Do not install/start the service, alter ACL/firewall/ports, expose a public
endpoint, register production handlers, activate Make execution, or enable
real API credentials as part of this offline increment.

## Follow-up verification and Guardian retry hardening

- Gateway Host focused tests expanded to 17/17 PASS. Worker entry opt-in bootstrap
  tests: 3/3 PASS. Worker/Gateway Pipe bootstrap tests: 7/7 PASS.
- Full platform suite: 325/325 PASS under Python 3.12 with ResourceWarning and
  SyntaxWarning promoted to errors; compileall passes.
- Guardian records now track confirmed process termination and Worker handle
  closure separately. Pipe and Job handles are zeroed only after a successful
  close confirmation. Maintenance retries only still-owned resources.
- Concurrent maintenance passes are serialized with a dedicated cleanup lock;
  snapshots return detached record copies so callers cannot mutate live resource
  ownership state. Fault-injection tests cover partial cleanup, retry without
  re-closing successful resources, detached snapshots, and concurrent retry.
- The Worker entry now resolves the pinned NT SERVICE account SID locally rather
  than trusting a SID string supplied through its environment. Its opt-in mode
  activates only when both rendezvous variables are present; the existing
  isolated executor does not supply them and remains on its original protocol.

Independent extracted checkpoint verification is recorded in Notion after
archive creation. This remains a fake/injected Host API contract, not production
SCM or real-service IPC acceptance.
