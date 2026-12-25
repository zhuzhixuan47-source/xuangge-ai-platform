# H2-C Guardian Owner Thread Fence Composition r1

Status: OFFLINE COMPOSITION / PRELIMINARY / OPEN
Date: 2026-12-20

## Scope

This increment composes the existing GuardianOwnerThread, TpmOwnerGenerationCoordinator, GuardianOwnerStore release-intent operation, and GuardianServiceHost owner-fence protocol.

New modules:
- src/xg_platform/guardian_owner_fence.py
- src/xg_platform/guardian_tpm_owner_fence.py

New tests:
- tests/test_guardian_owner_fence.py
- tests/test_guardian_owner_fence_host_integration.py
- tests/test_guardian_tpm_owner_fence.py

## Intended owner-thread sequence

1. The dedicated owner thread invokes the injected guard acquisition callback.
2. The guard is wrapped by a reconciliation proxy. If the owner-thread startup path observes an abandoned guard and reconciles the prior process identity, the TPM coordinator sees the same cached reconciliation result; it cannot accidentally perform a second, differently timed observer query.
3. On the owner thread, the identity provider returns the new Guardian process identity.
4. On that same owner thread, the coordinator factory receives the exact guard proxy and constructs the existing TPM/SQLite generation coordinator with the provisioned TPM backend, owner store and trusted process observer.
5. The coordinator performs its existing binding, prior-owner, TPM NV monotonicity and SQLite CAS checks. Only its durable generation result can be converted into a lease snapshot.
6. Lease assertions are queued onto the same owner thread.
7. Shutdown persists RELEASE_INTENT on that owner thread before the owner-thread queue is drained and the guard release is authorized.
8. Any generation, identity, release-intent or ownership uncertainty prevents lease issuance or release confirmation and retains/fences the owner thread.

The guardian_epoch field exposed to the current Guardian host protocol is the 128-bit guardian_instance_id; the monotonically increasing integer owner_generation remains the TPM NV / SQLite authority and is validated as positive before a lease snapshot is created.

## Test evidence

- Owner fence + host integration + TPM composition targeted tests: 12/12 PASS.
- Python 3.12 compileall: PASS.
- Full platform offline unittest suite: 698/698 PASS, 33.819s.
- A prior full-suite run before the final TPM composition helper also passed 695/695; the final 698-test run includes the three new TPM composition tests.

## Explicit non-claims

This is not a real Windows Guardian service and does not provide:
- a concrete Win32 Global Mutex adapter or real abandoned-mutex recovery;
- a real Windows process-instance observer;
- TPM transport, provisioning, NV index creation or hardware-backed test evidence;
- independent Guardian process isolation or authenticated IPC;
- SCM registration, service startup, Named Pipe server, ACL or process-token enforcement;
- production database path pinning / SQLite VFS / WAL native-lock evidence.

All TPM, mutex, process observer, identity and store dependencies remain injected. Tests use Fake guards/coordinators/stores. No production service was started, no TPM state was accessed or provisioned, and no system configuration was changed.

## Remaining P1/P0 gates

1. Independent review of the guard reconciliation proxy and all owner-thread timeout/failure transitions.
2. Concrete Windows Mutex adapter must prove same-thread acquire/assert/release and WAIT_ABANDONED behavior on the target Windows build.
3. Concrete process observer must bind PID, creation FILETIME, process identity and Guardian instance identity; UNKNOWN remains fail-closed.
4. Hardware TPM NV backend and pre-provisioned test index must verify binding, increment, independent readback, rollback/quarantine and power-loss uncertainty.
5. Dedicated Guardian process + authenticated Gateway IPC must replace any assumption that Python object/closure boundaries isolate hostile same-process code.
6. Only after the above may the host/listener/service lifecycle be evaluated for production readiness.

Overall H2-C remains FAIL / OPEN. SQLite 3.55.0 remains a candidate only; no SQLite upstream source or production platform code was modified in this increment.
