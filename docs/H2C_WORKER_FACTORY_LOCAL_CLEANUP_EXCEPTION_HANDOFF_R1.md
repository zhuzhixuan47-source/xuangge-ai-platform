# H2-C Worker Factory Local Cleanup Exception Handoff R1

Date: 2026-12-21

## Finding

The worker factory rollback handler closed locally-owned CRT descriptors and streams before reaching the native process acquisition handoff. Those local close operations caught only `OSError`. A `KeyboardInterrupt`, `SystemExit`, or other `BaseException` from `os.close()` or `stream.close()` could therefore escape the exception handler before the native process/thread HANDLE acquisition token was transferred to the caller. This left the already-created suspended native process without the intended `SuspendedProcessAcquisitionError` ownership handoff.

## Change

- Both local descriptor and stream rollback loops now catch `BaseException` per resource, record the exception on the original factory exception as `_factory_local_cleanup_errors`, and continue processing remaining local resources.
- The handler then always reaches native acquisition-token retention and cleanup/quarantine logic.
- The original factory exception remains the active exception when native cleanup is confirmed. If native cleanup is uncertain, the caller receives `SuspendedProcessAcquisitionError` carrying the native acquisition token; the native cleanup exception remains chained as the cause.
- This does not retry a descriptor or stream close whose outcome may be unknown.

## Regression

A deterministic test forces wrapper construction to fail after native process creation, injects `KeyboardInterrupt` into one local CRT descriptor close, then injects another interruption during native HANDLE cleanup. It verifies all remaining local close attempts proceed and the native acquisition token is still handed off with owner `worker_factory`, unreleased state, and native unknown-close evidence intact.

## Validation

- Suspended Process tests: 23/23 PASS.
- Python 3.12 compileall (`src tests tools/probes`): PASS.
- Full offline unittest suite: 826 tests PASS, exit 0 (33.485s).

## Limits

The recorded local close exceptions are attached to the original in-memory exception only; this is not a durable descriptor-recovery ledger. The change prevents a local cleanup interruption from bypassing native ownership handoff but does not prove the final CRT descriptor/stream state or Windows HANDLE state. Fake API tests do not establish production Guardian/SCM safety. No service was registered or started and no SCM, ACL, firewall, TPM, credentials, network endpoint, or system configuration was changed. H2-C remains FAIL/OPEN.
