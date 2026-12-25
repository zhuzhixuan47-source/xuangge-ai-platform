# H2-C Guardian Public DTO and Handle Isolation R1

Date: 2026-12-22

## Finding

The public launch_worker() return value exposed the live mutable GuardianRecord stored in the host. The public snapshot() API returned shallow copies that still exposed SuspendedWorker, process/thread handles, Job/Pipe handle values, and the connection object. Callers could therefore observe or misuse Guardian-owned native resources outside the host's lifecycle and cleanup boundary.

## Change

- Added frozen WorkerLaunchResult with request_id, handler_id, worker_pid, pipe_name, and state only.
- Added frozen GuardianSnapshot with scalar metadata and resource-pending/closed booleans only.
- launch_worker() returns a separately constructed WorkerLaunchResult after the internal record is stored.
- snapshot() constructs GuardianSnapshot values under _lock; it never returns GuardianRecord, SuspendedWorker, connection objects, or raw native handles.
- Internal Guardian records retain ownership of the original handles and connection; completion, quarantine retry, and shutdown continue to clean up through those internal records.
- Migrated the Windows Gateway Host Adapter integration test to exercise host.complete_worker() rather than manually extracting internal Worker/Job/Pipe resources from the launch result.

## Regression coverage

- Successful launch DTO is frozen and has no worker, process/thread handle, Job/Pipe handle, connection, or handshake nonce attributes.
- Snapshot DTO is frozen and has no internal object or raw handle attributes.
- Resource state is represented by pipe_handle_pending and job_handle_pending booleans.
- Launch-result and snapshot callers cannot mutate internal lifecycle state.
- Host completion continues through the original resource owners and retires the adapter's Pipe bundle, Job, process, and streams.

## Verification

- Gateway Service Host focused suite: 38/38 PASS.
- Windows Gateway Host Adapter suite: 57/57 PASS.
- Full offline unittest suite: 851/851 PASS, exit code 0.
- Python 3.12 compileall (src, tests, tools/probes): PASS.
- The pre-existing CLI argparse diagnostic for invalid action payment is printed by its test and does not affect the suite result.
- Source SHA-256: d710dbcbe298f2c16f33885c83b6c78c2965571c41e238f6dd6cd407bda5a8cd
- Gateway Host test SHA-256: db672cdd6ac31177f06ea84317888d95c0262caad28c59e92a9a5879e09d9a31
- Windows Adapter test SHA-256: 23ee31fc2e1fb198e41dc0b7b118556c33ad1a4aad7f77c900eaac591ae15bcb

## Scope and limitations

- This is an in-process public API ownership boundary; it does not add persistent Guardian state or recovery after host-process crashes.
- Tests use Fake/injected APIs and do not constitute production Windows, Guardian, or SCM acceptance.
- No service activation, Guardian registration, SCM/ACL/TPM/system configuration change, real tool execution, or trading operation was performed.
- H2-C overall remains FAIL/OPEN until Chat 5 completes independent audit and remaining acceptance work.
- The archive SHA-256 is recorded in the Notion handoff to avoid a self-referential hash inside the archived document.
