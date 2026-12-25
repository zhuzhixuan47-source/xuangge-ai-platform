# H2-C Host / Adapter ResumeThread Primary Thread HANDLE Close-Unknown Fence R1

Date: 2026-12-22
Owner: General Manager (Chat 11)
Independent auditor: Chat 5 (read-only)

## Finding

The native launcher records `NativeSuspendedProcess.thread_handle_close_outcome_unknown` when ResumeThread has committed but closing the primary-thread HANDLE raises. The Adapter cleanup entry previously checked stream-close and process-handle uncertainty, but did not check either the native primary-thread uncertainty marker or the process-wrapper marker before attempting worker handle cleanup.

That allowed cleanup to enter `process.close_thread_handle()` again after an uncertain primary-thread close. The wrapper may have its own guard in some implementations, but the Adapter must enforce the ownership boundary before invoking it.

## Change

In `src/xg_platform/windows_gateway_host_adapter.py`, `_close_worker_handles_locked` now returns False before any further Worker handle cleanup if any of these are set:
- stream close outcome unknown;
- process handle close outcome unknown;
- process wrapper `_thread_handle_close_outcome_unknown`;
- native `thread_handle_close_outcome_unknown`.

Added Host/Adapter integration regression:
`test_host_quarantines_resume_thread_handle_close_unknown_without_retry`.

The test injects a ResumeThread-side-effect/close-unknown interruption, confirms Host retains a QUARANTINED record, independent Pipe/Job cleanup proceeds, Worker handles remain pending, and public cleanup retry never invokes the thread-handle close wrapper.

## Verification

- New regression test: PASS.
- Full Windows Gateway Host Adapter suite: 60/60 PASS (after correcting the test to assert the Host's public pending state rather than the fake Pipe API's unrelated close-call list).
- Python 3.12 compileall for src/tests/tools/probes: PASS.
- Full offline suite: 856 tests, PASS, exit code 0 (33.834s).

## Limits

Fake/injected APIs only; this is not production Win32, Guardian, or SCM acceptance. No service activation, Guardian registration, SCM/ACL/TPM/system configuration changes, real tool execution, or trading. H2-C overall remains FAIL / OPEN.

## Read-only audit handoff

Chat 5: verify the exact source/test diff, confirm all four uncertainty markers gate Adapter cleanup before any worker handle close, inspect the deterministic Host lifecycle regression, independently run the focused Adapter suite and compileall, and report PASS/FAIL/NOT TESTED. Do not modify source, tests, or archive. Full 856-test rerun is NOT TESTED by auditor unless independently executed in the same full dependency tree.
