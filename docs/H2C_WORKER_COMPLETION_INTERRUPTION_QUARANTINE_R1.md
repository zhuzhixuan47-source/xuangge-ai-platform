# H2-C Worker Completion Interruption Quarantine R1

Date: 2026-12-21

## Finding

`GatewayServiceHost._complete_worker_locked()` transitioned a Worker record from RUNNING to COMPLETING before calling `wait_worker_result()` and `query_job_active_processes()`. Both boundaries caught only ordinary `Exception`. A process-level interruption (KeyboardInterrupt/SystemExit/GeneratorExit) could escape while the record remained COMPLETING. Maintenance retry only processes QUARANTINED records, so the interrupted Worker could become unserviceable by the cleanup retry path.

## Change

- Catch BaseException at the wait and Job active-process query boundaries.
- For an ordinary Exception, preserve the prior behavior: capture the execution error, proceed to Job-state verification, quarantine, and cleanup.
- For a process-level interruption during result wait, treat the Worker result as unknown, do not continue into Job query or native cleanup, set termination_confirmed=false, commit the record state as QUARANTINED, then re-raise the original interruption.
- For a process-level interruption during Job query (including the post-termination query), set termination_confirmed=false, transition to QUARANTINED, and re-raise before cleanup.
- Later maintenance can retry termination confirmation and resource cleanup. It does not re-run wait_worker_result or re-execute the Worker.
- The lifecycle lock remains managed by the existing context manager.

## Regression coverage

1. KeyboardInterrupt during result wait: QUARANTINED is visible before propagation; no Job query or close is attempted; maintenance retry retires resources without calling wait again.
2. KeyboardInterrupt during Job active-process query: QUARANTINED and unknown termination state are retained before propagation; maintenance retry retires resources without repeating Worker wait.

## Verification

- Gateway Service Host suite: 34/34 PASS.
- Python 3.12 compileall (`src tests tools/probes`): PASS.
- Full offline unittest suite: 847/847 PASS, exit code 0 (33.682s).
- Existing CLI argparse diagnostic for invalid action `payment` is known test-output noise; final suite result/exit code determines pass status.

## Scope and limits

No service was started; no Guardian was registered; no SCM, ACL, TPM, system configuration, network, credentials, or trading action was touched. This remains an offline Fake/injected API prototype. The quarantine record is process-local and does not provide persistent recovery after the host process crashes. H2-C remains FAIL/OPEN pending production Guardian ownership and Windows/SCM/IPC validation.
