# H2-C Host / Win32 Adapter Unknown Job-Close Integration R1

Date: 2026-12-22

## Purpose

Add an end-to-end regression at the GatewayServiceHost + Win32GatewayHostAdapter boundary for an irreversible native Job close whose wrapper raises after the close side effect.

## Risk addressed

Windows may recycle a numeric HANDLE after it has been closed. If the caller cannot determine whether CloseHandle took effect, retrying the same numeric value can close an unrelated resource. The Adapter already records _job_close_unknown and refuses a second native close. This increment verifies that the Host preserves the quarantine record and does not undermine that Adapter-level fence.

## Test

test_host_quarantines_adapter_job_close_unknown_without_second_native_close runs a complete fake-backed Host lifecycle. The fake Job marks itself closed and then raises KeyboardInterrupt from close_handle_confirmed(). The Adapter must classify the outcome as unknown. The Host must retain a quarantined record with job_handle_pending=True, while independent Pipe and Worker cleanup can finish. A later public Host retry must not invoke the native Job close again and must retain the unresolved record.

## Verification

- Windows Gateway Host Adapter focused suite: 58/58 PASS.
- Python 3.12 compileall (src, tests, tools/probes): PASS.
- Full offline unittest suite: 854/854 PASS, exit code 0 (33.723s).
- The existing CLI argparse diagnostic for invalid action payment is expected by its test and does not affect the suite result.
- Production source unchanged in this increment; this is integration regression coverage.
- Host source SHA-256: d710dbcbe298f2c16f33885c83b6c78c2965571c41e238f6dd6cd407bda5a8cd
- Adapter source SHA-256: 4726552522faf98571aeaf78de3b4bc2d655d2ff2bd3a2a220d931783f79ae3a
- Adapter test SHA-256: bd497f0dd8b3cca2ee7d05cfb4cf692349c3c9bfd9c4f1e4fac21663d09c1d4d

## Limits

- Native Win32 calls are injected fakes; this is not production Windows/Guardian/SCM acceptance.
- Archive contains the two source modules, target adapter test module, and this report; it is not a self-contained full-project snapshot. The 854-test run used the current full worktree.
- No service activation, Guardian registration, SCM/ACL/TPM/system configuration change, real tool execution, or trading operation occurred.
- H2-C overall remains FAIL/OPEN pending remaining independent audit and production-boundary acceptance.
