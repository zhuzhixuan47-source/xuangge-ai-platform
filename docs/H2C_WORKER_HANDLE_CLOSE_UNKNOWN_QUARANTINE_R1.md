# H2-C Worker Process / Thread Handle Close Unknown Outcome Quarantine R1

## Finding

The Worker wrapper's process `_NativeHandle.Close()` and primary-thread `close_thread_handle()` updated their closed/zero state only after `close_handle()` returned. If the native CloseHandle side effect occurred and Python then received BaseException before the state commit, the wrapper retained the numeric handle as apparently open. Gateway shutdown retry could issue CloseHandle again against a handle that may already have been closed and recycled.

## Fix

- `_NativeHandle` now tracks `close_outcome_unknown`; it sets this marker and re-raises any BaseException from the native close call. Subsequent Close calls fail closed without invoking CloseHandle again.
- `SuspendedWorkerProcess` now tracks `_thread_handle_close_outcome_unknown`; primary-thread close uses the same unknown-outcome fence and retains the numeric handle as evidence, while prohibiting retry.
- A definite API `False` remains a normal confirmed failure and does not set the unknown marker, preserving the existing retry behavior.
- Gateway adapter's existing `close_worker_handles()` catches ordinary Exception and returns False, leaving the Worker and acquisition token strongly referenced. A first BaseException propagates; a later retry reaches the wrapper's marker and does not reissue CloseHandle.
- Python stream close remains idempotently checked through each stream's `closed` property before another close attempt.

## Regression evidence

- Process-handle test injects KeyboardInterrupt after the simulated native side effect; second Close is rejected and native call count remains one.
- Primary-thread-handle test performs the same injection; numeric handle evidence remains, marker is set, second close is rejected, and native call count remains one.
- Suspended process tests: 14/14 PASS.
- Gateway Adapter tests: 34/34 PASS.
- Python 3.12 compileall `src tests tools/probes`: PASS.
- Full offline platform suite: 805 tests / 34.225s / OK / exit 0.

## Limits

The unknown markers live in process memory and intentionally retain the Worker record/token. They do not prove whether Windows closed the handle and do not provide durable recovery after the owning process exits. Fake API fault injection is not production Guardian/SCM validation. No service was registered or started; no SCM, ACL, firewall, TPM, credential, network endpoint, or system configuration was changed. H2-C remains FAIL/OPEN.
