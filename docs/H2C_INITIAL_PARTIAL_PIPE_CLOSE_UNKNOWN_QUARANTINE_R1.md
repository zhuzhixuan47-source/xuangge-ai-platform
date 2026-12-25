# H2-C Initial Partial Pipe Close Unknown-Outcome Quarantine R1

Date: 2026-12-21

## Finding

The initial cleanup path in `Win32GatewayHostAdapter.create_session_pipe()` attempted to close a newly acquired native Pipe HANDLE when bundle construction/ownership transfer failed. It caught only `Exception` and converted it to `closed=False`, then enqueued a retryable `pipe_partial_acquisition` record. A close callback could have performed the native close side effect and then raised `RuntimeError`/`OSError`; maintenance would submit the same HANDLE again. A `KeyboardInterrupt`/other `BaseException` could escape before the unresolved owner record was retained.

## Change

- Catch `BaseException` specifically around the initial native Pipe close.
- Before propagating/raising, append the original bundle, acquisition token and API as an unresolved record with `handle_alias=True` and an explicit unknown-outcome reason.
- Ordinary exceptions are surfaced as `PartialPipeAcquisitionError` with the retained bundle/token; interruption-class BaseException is re-raised unchanged only after the quarantine record is committed.
- Explicit `False` remains a confirmed failure and keeps the existing retryable `handle_alias=False` path. A positively confirmed `True` still permits token retirement.

## Regression coverage

- Inject `RuntimeError` after a simulated native close side effect; verify the bundle/token are retained, the record is quarantined, and maintenance does not issue a second close.
- Inject `KeyboardInterrupt` after the same side effect; verify the record is committed before interruption propagates and maintenance does not issue a second close.

## Validation

- Gateway Adapter tests: 46/46 PASS.
- Python 3.12 compileall (`src tests tools/probes`): PASS.
- Full offline unittest suite: 822 tests PASS, exit 0 (34.237s).

## Limits

Quarantine is in-process only and does not prove the final Windows HANDLE state or provide crash-persistent recovery. Fake/injected API tests are not production Guardian/SCM evidence. No service was registered or started; no SCM, ACL, firewall, TPM, credentials, network endpoint, or system configuration was changed. H2-C remains FAIL/OPEN pending independent audit and production Guardian/SCM implementation.
