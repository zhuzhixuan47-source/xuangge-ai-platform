# H2-C Host / Win32 Adapter Unknown Process-Handle Close Integration R1

Date: 2026-12-22

## Purpose

Add end-to-end regression coverage at the GatewayServiceHost + Win32GatewayHostAdapter boundary for a Worker process HANDLE whose native Close operation takes effect and then raises KeyboardInterrupt.

## Risk addressed

A Windows HANDLE may be recycled after native close. An uncertain close outcome must not trigger a second close against the same numeric HANDLE. The Adapter already marks process_handle_close_outcome_unknown and refuses subsequent worker-handle cleanup. This increment verifies that the Host retains the unresolved Worker ownership record while allowing independent Pipe and Job cleanup to complete.

## Test

test_host_quarantines_adapter_process_close_unknown_without_second_native_close launches a fake-backed Worker through GatewayServiceHost. Its process handle Close method marks itself closed and then raises KeyboardInterrupt. The test verifies that Host records QUARANTINED, Pipe and Job cleanup are complete, worker_handles_closed remains false, Adapter retains the Worker and unknown-outcome fence, and a subsequent public retry does not call native Close again.

## Verification

- Windows Gateway Host Adapter focused suite: 59/59 PASS.
- Python 3.12 compileall (src, tests, tools/probes): PASS.
- Full offline unittest suite: 855/855 PASS, exit code 0 (33.803s).
- Existing CLI argparse diagnostic for invalid action payment is expected by its test and does not affect the suite result.
- Production source unchanged in this increment; only integration regression coverage was added.
- Host source SHA-256: d710dbcbe298f2c16f33885c83b6c78c2965571c41e238f6dd6cd407bda5a8cd
- Adapter source SHA-256: 4726552522faf98571aeaf78de3b4bc2d655d2ff2bd3a2a220d931783f79ae3a
- Adapter test SHA-256: 69e4f885f57cf4b95897148325c71af7aef4d89b2e9ccaee3d19e2b9ee43d675

## Limits

- Native Win32 calls are injected fakes; this is not production Windows/Guardian/SCM acceptance.
- Archive contains the two source modules, target adapter test module, and this report; it is not a self-contained full-project snapshot. The 855-test run used the current full worktree.
- No service activation, Guardian registration, SCM/ACL/TPM/system configuration change, real tool execution, or trading operation occurred.
- H2-C overall remains FAIL/OPEN pending remaining independent audit and production-boundary acceptance.
