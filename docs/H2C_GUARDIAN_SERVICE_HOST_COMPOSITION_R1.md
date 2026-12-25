# H2-C Guardian Service Host Composition r1

Status: OFFLINE COMPOSITION PROTOTYPE; no SCM, production IPC, durable owner fence, or Win32 adapter is implemented.

## Purpose

Compose the existing Guardian recovery supervisor behind a lifecycle gate that makes the startup order explicit and testable. The module is not a Windows Service implementation and must not be used as a production listener host.

## Required order

1. Acquire an injected cross-process exclusive owner-fence lease.
2. Validate the lease's opaque `guardian_epoch` and `owner_instance_id`; re-check that the lease is current.
3. Start the existing Guardian recovery supervisor.
4. If recovery is incomplete, remain `RECOVERY_ONLY`; do not start the IPC listener.
5. Only after the supervisor reports READY, re-check the owner fence and start the injected IPC listener bound to that epoch.
6. Re-check the fence after listener startup before publishing host READY.

## Stop and failure rules

- A stale/lost owner fence moves the host to FENCED, stops Supervisor acceptance, and attempts to stop the listener. It never releases a stale lease.
- If listener shutdown is unconfirmed, the host retains the lease reference and does not claim STOPPED.
- Normal shutdown stops Supervisor acceptance, confirms listener stop, then releases the exact owner lease.
- Any startup/listener/release uncertainty fails closed and retains the lease reference.
- The in-process lifecycle lock only serializes this object. It is not a substitute for the required cross-process fence.

## Explicit non-claims

- `GuardianOwnerFence` and `GuardianIpcListener` are injected protocols only. Test doubles do not prove cross-process exclusion, durable epoch fencing, mutual authentication, or Named Pipe ACL correctness.
- No SCM service registration/start, no actual Named Pipe listener, no real process identity observation, no ticket verification/key custody, and no OS resource creation/closure are performed.
- Existing `GatewayServiceHost` remains a frozen historical/Fake prototype and is not composed or invoked here.

## Verification

The focused tests exercise order, recovery gating, stale-fence checks, listener startup/shutdown failure, lease retention, and idempotent start/stop behavior with Fake dependencies only.
