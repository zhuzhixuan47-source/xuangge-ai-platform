# H2-C ResumeThread Call Outcome Unknown Fence R1

Date: 2026-12-22
Owner: General Manager (Chat 11)
Independent auditor: Chat 5 (read-only)

## Finding

The launcher previously set `resume_committed` only after `resume_thread()` returned and its result was validated. If the native ResumeThread call decremented the suspend count but Python observed a BaseException before receiving/assigning the return value, the process record did not distinguish that ambiguous outcome. A retry could issue ResumeThread again.

An unexpected returned suspend count other than exactly 1 is also not retryable: ResumeThread has already decremented the count, and another call could resume the thread unexpectedly.

## Change

- Added `NativeSuspendedProcess.resume_outcome_unknown`, default false.
- `WindowsSuspendedProcessLauncher.resume()` now marks the outcome unknown if the ResumeThread call raises BaseException, or if its returned value is not an exact int equal to 1.
- Any later resume attempt fails closed before another native ResumeThread call.
- Confirmed `terminate_and_close()` can still terminate, wait, and retire the still-owned handles after a resume-outcome-unknown state; it does not retry ResumeThread.

## Regression coverage

- `test_resume_api_interruption_after_possible_side_effect_is_never_retried`: injects interruption in ResumeThread, verifies unknown marker, rejects second resume, then safely terminates/waits/closes both still-owned handles.
- `test_unexpected_resume_suspend_count_is_not_retried`: injects previous suspend count 2, verifies outcome becomes unknown and a second ResumeThread call is prohibited.
- Existing resume commit / thread-handle close-unknown tests remain in the focused suite.

## Verification

- Windows Suspended Process suite: 28/28 PASS.
- Python 3.12 compileall for src/tests/tools/probes: PASS.
- Full offline suite: 858/858 PASS, exit code 0 (33.849s).
- The argparse diagnostic for the deliberately invalid CLI action `payment` is expected test output and does not affect the passing suite.

## Limits

Fake/injected API only; not production Win32, Guardian, or SCM acceptance. No service activation, Guardian registration, SCM/ACL/TPM/system configuration changes, real tool execution, or trading. H2-C overall remains FAIL / OPEN.

## Read-only audit handoff

Chat 5: verify ZIP/member hashes and CRC; inspect that both exception and unexpected return paths set `resume_outcome_unknown`; confirm subsequent resume is blocked before native API invocation; confirm termination/wait/handle retirement remains available and does not call ResumeThread again; independently run the archive target tests and compileall. Full 858-test suite should be NOT TESTED unless independently rerun in the same full tree. Do not modify source, tests, or archive.
