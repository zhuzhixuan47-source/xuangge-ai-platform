# H2-C Worker Resume Retry State Commit Recovery R1

Date: 2026-12-21

## Finding and fix

Addressed the R1 finding in `WindowsSuspendedProcessLauncher.resume()`. `NativeSuspendedProcess` now carries a monotonic `resume_committed` state. The state is committed immediately after `ResumeThread` returns the required previous suspend count of 1. If the following thread-HANDLE close returns explicit False, a retry skips `ResumeThread` and retries only `CloseHandle`. If close raises any `BaseException`, the existing unknown-outcome marker is set and subsequent resume/termination retries fail closed without another native call. A call after successful resume and handle retirement is rejected as already completed.

## Regression coverage

- ResumeThread success + first CloseHandle returns False: retry closes the handle, and ResumeThread call count remains exactly one.
- CloseHandle side effect followed by KeyboardInterrupt: resume commit and unknown-close marker remain set; retry performs neither ResumeThread nor CloseHandle again.
- Existing duplicate-resume rejection remains covered.

## Validation

- Suspended Process suite: 25/25 PASS.
- Python 3.12 compileall for `src tests tools/probes`: PASS.
- Full offline unittest suite: 828 tests PASS, exit code 0 (34.289s).

## Limits

Tests use injected/Fake APIs; they do not establish production Windows Guardian/SCM safety or prove native HANDLE state under real OS races. The resume commit marker is in-memory and is not a crash-persistent transaction record. No service was started or registered; no SCM, ACL, firewall, TPM, credential, network endpoint, or system configuration was changed. H2-C remains FAIL/OPEN pending independent review and production-boundary work.
