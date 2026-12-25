# H2-C Guardian Mutex Cross-Session Probe Harness r1

## Purpose

Prepare a controlled native Windows test for the distinction between the `Global\` and `Local\` named-object namespaces across two already-existing interactive logon sessions. The harness never creates a user, logon session, scheduled task, service, or RDP connection. It does not alter ACLs or persistent OS configuration.

## Harness modes

File: `tests/native_windows_mutex_probe.py` (opt-in; not discovered by ordinary unittest).

- `cross-session-owner <shared-folder>`: run in session A. Creates unique temporary `Global\XGGuardianCrossSession_<uuid>` and `Local\XGGuardianCrossSession_<uuid>` mutexes, initially owned by the owner thread; records its session ID and object names in a manifest; waits for a client from another session; releases both; verifies the client's result; closes both handles.
- `cross-session-client <shared-folder>`: run in session B. Reads the manifest and obtains its session ID. It refuses to run if session IDs match. It must observe the session-A `Local\` object as absent (`ERROR_FILE_NOT_FOUND=2`), open the `Global\` object, observe `WAIT_TIMEOUT` while session A owns it, then acquire it after session A releases it. It writes a result manifest for the owner.
- Both modes use unique names and finite waits. The owner has a 180-second client-arrival window and a 30-second result window. No stale named object is intentionally retained after successful completion.

## Execution prerequisites

- Two interactive Windows logon sessions must already exist and be accessible to the operator. Prefer the same Windows account in both sessions so default object DACL differences do not confound namespace visibility.
- Run owner and client from the same project checkout/shared folder. The client must be started from the other session's desktop, not from a child process in session A.
- If a second session is not already available, stop here. Do not create a service, scheduled task, new user, remote session, or change system policy merely to run this test.
- A different account may receive `ERROR_ACCESS_DENIED` on the Global object due to its default DACL; that is an ACL result, not evidence that the Global namespace is absent. Record it separately and do not weaken ACLs to force a pass.

## Current execution evidence

- The current Desktop Commander process is in Windows Session ID 1.
- The client guard was executed with an owner manifest also marked Session ID 1. It refused with `REFUSED: client is in the same Windows session; cross-session evidence would be invalid`; the refusal regression passed.
- Existing native probes were rerun successfully after adding the harness: 8 processes / 240 Global Mutex acquisitions / overlap 0; WAIT_TIMEOUT then recovery; two-process WAIT_ABANDONED; restricted DACL negative access check (`ERROR_ACCESS_DENIED=5`); cleanup. `NATIVE_WINDOWS_MUTEX_PROBES=ALL_PASS`.
- Python 3.12 `compileall src tests`: PASS.

## Not yet established

- No second-session client was run. Therefore cross-session `Global\` visibility and `Local\` isolation remain OPEN.
- This harness tests Windows object namespace behavior only. It does not prove a real Guardian service token, service SID activation, SCM lifecycle, production DACL/owner validation, TPM ownership, Guardian owner-gate recovery, or independent Guardian process/IPC integration.
- Do not interpret same-session multiprocess tests as cross-session evidence. H2-C remains FAIL / OPEN.

## Manual two-session execution (only if a second session already exists)

1. In session A, create a temporary shared folder under the project `data` directory and launch:
   `py -3.12 tests/native_windows_mutex_probe.py cross-session-owner <shared-folder>`
2. Copy the exact shared-folder path shown to the operator.
3. In session B, from the same project checkout, launch:
   `py -3.12 tests/native_windows_mutex_probe.py cross-session-client <shared-folder>`
4. Return to session A and collect `CROSS_SESSION_NAMESPACE_PROBE=PASS` plus the two distinct session IDs.
5. Remove the temporary shared folder only after both processes exit and all handles are confirmed closed.

Do not start a second session or change Windows configuration solely to satisfy this test without explicit user approval.


## R1 follow-up: active-marker ownership regression hardening

A code review found that the original multiprocess stress worker attempted to unlink the shared active marker in `finally` even when `O_EXCL` creation failed. A losing contender could therefore remove a marker owned by another contender, weakening the overlap detector under exactly the failure condition it is intended to detect. This was a test-harness defect; it is not evidence that an overlap occurred in the prior 240-acquisition run.

Fix: the worker now sets `marker_owned=True` only after successful `os.open(..., O_CREAT | O_EXCL ...)` and unlinks the marker only when that flag is true. The mutex is still released in `finally`.

New native negative-control probe: pre-create the marker with sentinel bytes, run a contender against a unique Global mutex, require the contender to fail with `OVERLAP`, and verify the pre-existing marker remains byte-for-byte unchanged. Result: `NATIVE_MARKER_OWNERSHIP_GUARD=PASS`.

Post-fix Windows native probe: 8 processes / 240 acquisitions / overlap=0; marker ownership negative control PASS; WAIT_TIMEOUT recovery PASS; two-process WAIT_ABANDONED PASS; restricted-DACL negative access check ERROR_ACCESS_DENIED=5 PASS; cleanup PASS; `NATIVE_WINDOWS_MUTEX_PROBES=ALL_PASS`.

Python 3.12 compileall `src tests`: PASS. Full platform unittest after this change: see the checkpoint report appended below after execution. This remains an opt-in native test harness, not a cross-session run or production Guardian acceptance.

Full platform offline unittest after marker ownership fix: Ran 730 tests in 34.678s |  | OK.
