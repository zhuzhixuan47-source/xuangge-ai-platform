# H2-C Worker Resume Retry State Review R1

Date: 2026-12-21

## Finding — OPEN / P1

Static review of `src/xg_platform/windows_suspended_process.py`, `WindowsSuspendedProcessLauncher.resume()` (approximately lines 157-173), found that the method calls `ResumeThread` and then closes the primary thread HANDLE. If `ResumeThread` returns the expected previous suspend count of 1 but the subsequent `CloseHandle` returns explicit False, the method raises while leaving `process.thread_handle` nonzero and recording no “already resumed” state.

A later call to `resume(process)` therefore calls `ResumeThread` again before retrying the handle close. The second call is not a close-only retry; it submits another resume operation against a thread that has already been resumed. With a nonstandard suspend count or a caller that retries after the close failure, this can change the thread suspend count unexpectedly and violates a single-commit resume contract.

The existing unknown-close flag only covers exceptions from CloseHandle. It does not cover the determinate False result after a successful ResumeThread.

## Required remediation

- Add an explicit monotonic resume-committed state to `NativeSuspendedProcess` (or an equivalent transaction state).
- Commit that state immediately after validating `ResumeThread`'s return value.
- On subsequent calls after resume commit, never call `ResumeThread` again; permit only the thread-HANDLE close retry if the close result was a determinate False.
- Preserve fail-closed behavior for unknown CloseHandle outcomes.
- Add deterministic tests: ResumeThread succeeds + CloseHandle returns False; second call performs no second ResumeThread and retries only CloseHandle. Also cover CloseHandle side-effect-then-BaseException and ensure no second ResumeThread or CloseHandle occurs.

## Validation status

NOT TESTED — this is a static finding only. No source or test files were modified in this review. No service was started, no Guardian was registered, and no SCM/ACL/TPM/system settings were changed.

H2-C remains FAIL/OPEN.