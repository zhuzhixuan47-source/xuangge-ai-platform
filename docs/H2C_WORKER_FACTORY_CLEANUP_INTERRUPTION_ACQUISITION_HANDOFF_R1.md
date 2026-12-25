# H2-C Worker Factory Cleanup Interruption Acquisition Handoff R1

Date: 2026-12-21

## Finding

`create_suspended_worker_process()` creates a suspended native process, then constructs the Python stdin/stdout wrappers. If wrapper construction fails, its exception handler attempts `launcher.terminate_and_close(native)`. The old handler caught only `Exception`. A `KeyboardInterrupt` or other `BaseException` raised after a native close side effect escaped before the `SuspendedProcessAcquisitionError` handoff, so the caller did not receive the acquisition token that retains the native process/thread HANDLE evidence. The launcher had already marked the affected close outcome unknown, but the ownership token could be lost when the factory frame unwound.

## Change

- Ensure any extant native result has a `ResourceAcquisition` owner token before cleanup handoff. If a custom launcher omitted one, create and attach a `worker_factory` token; if the token is still owned by `launcher`, transfer it to `worker_factory`.
- Catch `BaseException` from `terminate_and_close()` during factory rollback, preserve it as the cause, and convert the incomplete rollback into `SuspendedProcessAcquisitionError` carrying the acquisition token.
- Release the token only when native cleanup returned confirmed `True`; unknown/interrupted cleanup remains owned by `worker_factory` and is exposed to the caller for quarantine.

## Regression

A deterministic test forces `fdopen()` to fail after native creation, then injects `KeyboardInterrupt` from native thread-handle close. It verifies the surfaced acquisition exception retains the exact native result, owner remains `worker_factory`, token is unreleased, and the thread HANDLE unknown flag/evidence remain present.

## Validation

- Suspended Process tests: 22/22 PASS.
- Python 3.12 compileall (`src tests tools/probes`): PASS.
- Full offline unittest suite: 825 tests PASS, exit 0 (34.172s).

## Limits

This is an in-process ownership handoff only. It does not provide durable recovery after process crash or prove the final OS HANDLE state. The test uses injected APIs and does not constitute production Guardian/SCM validation. No service was registered or started and no SCM, ACL, firewall, TPM, credential, network endpoint, or system configuration was changed. H2-C remains FAIL/OPEN.
