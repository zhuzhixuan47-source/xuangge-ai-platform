# H2-C Partial Native Result Close Unknown-Outcome Quarantine R1

Date: 2026-12-21

## Finding

Read-only lifecycle review found that `WindowsSuspendedProcessLauncher.cleanup_partial_result()` closed malformed native process/thread handles without the unknown-outcome guards already used by `resume()` and `terminate_and_close()`. If `CloseHandle` took effect and then the API wrapper raised an ordinary exception, the method returned `False` while retaining the numeric handle. A later maintenance retry could submit the same possibly recycled HANDLE again.

## Change

- Refuse partial-result cleanup before any native operation when either `thread_handle_close_outcome_unknown` or `process_handle_close_outcome_unknown` is set.
- Wrap each raw `close_handle()` call independently. Any `BaseException` sets the corresponding unknown flag before propagation; ordinary `Exception` remains caught by the existing outer handler and returns `False`.
- Preserve the numeric handle as evidence, keep the acquisition token unreleased, and prohibit all subsequent cleanup retries after an unknown close outcome.
- Preserve existing deterministic `False` semantics: a returned `False` is still a confirmed API failure and remains retryable under the prior behavior.

## Regression coverage

- Thread handle: fake close performs its side effect then raises `RuntimeError`; verify unknown flag, retained numeric handle/token, and no second close on retry.
- Process handle: thread close succeeds, process close performs its side effect then raises `RuntimeError`; verify process unknown flag, process handle/token retained, and no second close on retry.

## Validation

- Suspended Process tests: 19/19 PASS.
- Python 3.12 compileall (`src tests tools/probes`): PASS.
- Full offline unittest suite: 820 tests PASS, exit 0 (34.208s).

## Limits

Unknown-outcome flags are in-process state only. They do not prove whether Windows actually closed the HANDLE and do not provide crash-persistent recovery. Fake API fault injection is not production Guardian/SCM evidence. No service was registered or started; no SCM, ACL, firewall, TPM, credentials, network endpoint, or system configuration was changed. H2-C remains FAIL/OPEN pending independent audit and production Guardian/SCM implementation.
