# H2-C Worker Launcher Raw Handle Close Unknown Quarantine R1

## Finding
Independent read-only audit reproduced a P1 in `WindowsSuspendedProcessLauncher.terminate_and_close()` and identified the same unguarded close boundary in `resume()`: a native CloseHandle side effect followed by a Python exception could leave the numeric handle available for a second close.

## Change
- `NativeSuspendedProcess` now records separate process/thread handle close-outcome-unknown flags.
- `resume()` quarantines the thread handle on any `BaseException` from close and rejects subsequent resume attempts before touching the native API.
- `terminate_and_close()` refuses entry when either handle outcome is unknown; it quarantines each handle independently on any `BaseException`, preserves the numeric handle as evidence, and rethrows.
- Explicit `False` remains a determinate close failure and retains the prior retry semantics.

## Regression coverage
- Thread-handle side-effect-then-KeyboardInterrupt in termination cleanup: second cleanup does not call CloseHandle again.
- Process-handle side-effect-then-KeyboardInterrupt after thread close: second cleanup does not call CloseHandle again.
- Resume-thread close side-effect-then-KeyboardInterrupt: repeated resume and termination cleanup are fenced; ResumeThread is not repeated.

## Validation
- `tests.test_windows_suspended_process`: 17/17 PASS.
- Python 3.12 compileall `src tests tools/probes`: PASS.
- Full offline suite: 811 tests PASS, exit 0 (34.958s).

## Limits
Unknown markers are in-memory only and do not establish whether Windows actually closed the handle or provide crash-surviving recovery. Fake API injection is not production Guardian/SCM evidence. No service registration/start, SCM/ACL/firewall/TPM/credential/network/system configuration changes were made. H2-C remains FAIL/OPEN pending independent audit and production architecture work.
