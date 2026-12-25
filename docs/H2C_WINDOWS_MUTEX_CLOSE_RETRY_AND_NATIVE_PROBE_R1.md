# H2-C Windows Mutex Close Retry + Native Win32 Probe r1

Date: 2026-12-20
Status: PRELIMINARY / OPEN — adapter-level evidence only

## Change

Updated src/xg_platform/windows_guardian_fence.py with WindowsGlobalMutexGuard.retry_close_after_release().

The existing release path has two distinct native operations:
1. ReleaseMutex relinquishes mutex ownership.
2. CloseHandle releases the process handle reference.

Previously, when ReleaseMutex succeeded but CloseHandle failed, the guard correctly marked itself poisoned and retained the process-local registry entry, but had no supported cleanup retry. Calling release() again was unsafe because ownership had already been relinquished. The new method retries only CloseHandle, never ReleaseMutex, and:
- requires ReleaseMutex to have already succeeded;
- requires the original live Python owner thread;
- leaves the guard poisoned and never restores owner operations;
- retains the handle and registry entry on failed/raising CloseHandle;
- clears the registry only after CloseHandle returns exact True;
- is idempotent after a confirmed close.

No change was made to WAIT_ABANDONED policy, release semantics, owner-generation policy, process observer disposition rules, or production service composition.

## Tests

- tests/test_windows_guardian_fence.py: 34/34 PASS.
- Python 3.12 compileall: PASS.
- Full platform offline unittest suite: 699/699 PASS, 33.700s.
- New regression cases:
  - CloseHandle failure after successful ReleaseMutex can be retried without a second ReleaseMutex call.
  - CloseHandle retry is restricted to the original live owner thread.
  - Retry failure preserves quarantine; success closes and removes registry entry without unpoisoning the guard.

## Real Windows native probes

Executed on the authorized Windows 11 PC using the existing narrow Win32 adapters:

1. Same-thread lifecycle: a unique temporary Global namespace mutex was created, waited on, asserted on the acquiring thread, released and closed: PASS.
2. Process identity: the current Python process was opened with SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION; creation FILETIME was read; WindowsProcessInstanceObserver re-opened and double-checked liveness/creation time; returned MATCH; handle cleanup completed with no pending close: PASS.
3. Real abandoned-owner recovery across two independent processes:
   - A parent process held a non-owning handle to keep the unique named mutex object alive.
   - A child process acquired the mutex and exited abruptly without ReleaseMutex or CloseHandle.
   - The parent then acquired the same mutex and received WAIT_ABANDONED.
   - The abandoned guard remained fenced before reconciliation.
   - WindowsProcessInstanceObserver observed the prior child PID as NOT_FOUND.
   - Only after that trusted disposition did the guard open its owner gate and release/close successfully.
   - Result: NATIVE_TWO_PROCESS_WAIT_ABANDONED=PASS; PRIOR_PROCESS_DISPOSITION=NOT_FOUND; ABANDONED_OWNER_GATE_RECONCILED_AND_RELEASED=PASS.

All native probes used unique disposable Global mutex names and closed all retained handles. They did not alter persistent OS configuration.

These probes prove only that these exact Win32 API paths worked in this one interactive Windows session. They do not prove service-account permissions, cross-session contention, ACL isolation, process-token SID identity, high-contention stress behavior, TPM integration, SCM deployment or production readiness. The prior-owner record in the abandoned probe was supplied by a test-only in-memory store; observer liveness/creation checks were native Windows calls.

## Remaining OPEN risks

1. Repeat native abandoned-owner tests under contention and across Windows sessions, including WAIT_TIMEOUT, WAIT_FAILED, PID reuse and observer UNKNOWN; preserve a disposable test-only name and subprocess harness.
2. Global mutex DACL and service SID isolation are not implemented or proven; CreateMutexW currently uses default security attributes.
3. A thread-ID query failure immediately after acquisition quarantines the raw handle in the process-local registry; it is deliberately not released from an unknown thread, but recovery/cleanup is process-lifetime only.
4. The process observer proves PID + creation FILETIME, not application-level owner/Guardian instance IDs or service-token identity.
5. Python object/closure boundaries are not security boundaries. Dedicated Guardian process + authenticated IPC remains required against hostile same-process code.
6. Hardware TPM, SCM service, production Listener, Gateway, worker, pipe, credential and trading actions remain outside this increment.

Overall H2-C remains FAIL / OPEN. This increment is not a production security acceptance.
