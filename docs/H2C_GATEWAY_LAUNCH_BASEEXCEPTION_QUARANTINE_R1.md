# H2-C Gateway Launch BaseException Quarantine R1

Date: 2026-12-21

## Finding

`GatewayServiceHost._launch_worker_locked()` only caught `Exception` around the multi-step Worker launch transaction. A `KeyboardInterrupt`, `SystemExit`, or other `BaseException` after the Worker had resumed (including during peer authentication / one-time request send) bypassed the launch rollback entirely. The host could therefore lose its Guardian-level record while the adapter still owned Worker, Job, and Pipe resources. The same gap existed in rollback sub-steps: a `BaseException` during termination confirmation, Pipe disconnect/close, Job close, or Worker-handle close could escape before a QUARANTINED record was committed.

## Change

- Catch `BaseException` at the launch transaction boundary so every interruption after a Worker object has been returned enters rollback.
- Catch `BaseException` independently around termination, active-process confirmation, Pipe disconnect/close, Job close, and Worker-handle close. A failed or interrupted cleanup step marks cleanup unconfirmed and does not erase the remaining numeric resource identifiers or object references.
- If any resource remains unresolved, commit a `GuardianRecord` in `QUARANTINED` state before propagating a process-level interruption.
- Preserve the existing public error behavior for ordinary `Exception`: convert to `GatewayHostError` after rollback. Propagate `KeyboardInterrupt` / `SystemExit` / `GeneratorExit` unchanged, but only after cleanup has completed or unresolved ownership has been recorded.
- No Worker handler is replayed during quarantine retry; retry continues to operate only on retained resources.

## Regression coverage

1. `KeyboardInterrupt` during peer authentication after Worker resume: verify termination, active-process query, Pipe disconnect/close, Job close, and Worker-handle close all execute before the original interruption propagates; no quarantine remains when all cleanup is confirmed.
2. `KeyboardInterrupt` during peer authentication plus side-effect-then-`KeyboardInterrupt` during Pipe disconnect: verify a QUARANTINED Guardian record is committed before propagation, retaining Pipe handle and connection state; then verify a later cleanup retry retires the record without relaunch.

## Verification

- Gateway Service Host suite: 29/29 PASS.
- Python 3.12 compileall (`src tests tools/probes`): PASS.
- Full offline unittest suite: 842/842 PASS, exit code 0, 34.082s.
- Existing CLI argparse diagnostic remains in test output: `xg-platform submit` rejects the invalid action `payment`; it does not fail the unittest suite.

## Files

- `src/xg_platform/gateway_service_host.py`
- `tests/test_gateway_service_host.py`
- `docs/H2C_GATEWAY_LAUNCH_BASEEXCEPTION_QUARANTINE_R1.md`

## Safety boundary

Guardian records and quarantine remain in-process only. This does not provide crash-persistent ownership recovery, prove final Windows HANDLE state, or establish a production Guardian/SCM deployment. Tests use injected Fake APIs. No service was started or registered; no SCM, ACL, TPM, system configuration, network exposure, credentials, real API, or trading actions were changed.
