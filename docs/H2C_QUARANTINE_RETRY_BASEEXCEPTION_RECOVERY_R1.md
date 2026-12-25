# H2-C Quarantine Retry BaseException Recovery R1

Date: 2026-12-21

## Finding

After launch rollback was hardened for BaseException, the maintenance path `GatewayServiceHost._retry_quarantined_cleanup_locked()` still caught only ordinary `Exception`. A process-level interruption during a retry could escape immediately, skipping later independent cleanup steps (Job close and Worker handle close) even when termination had already been confirmed. A side-effect-then-interrupt could also leave the outcome unknown; the resource record must remain retained.

## Change

- Each retry cleanup stage now catches `BaseException` long enough to preserve state and continue only those later cleanup steps that remain safe.
- If termination confirmation is interrupted or fails, no Pipe/Job/Worker handles are closed.
- If Pipe disconnect/close is interrupted after termination is confirmed, the Pipe handle remains recorded as unresolved; independent Job and Worker-handle cleanup still proceeds.
- If Job close is interrupted, the Job handle remains recorded as unresolved; Worker-handle cleanup still proceeds.
- If Worker-handle close is interrupted, its closed flag remains false.
- The first process-level interruption is re-raised only after the current record's safe cleanup attempts and retained-state bookkeeping are complete. The cleanup lock is released by the existing `finally`.
- Shutdown remains fail-closed: after interruption, `_shutdown_requested` stays true, new Worker launches are rejected, and a later shutdown call can retry retained resources.
- Ordinary exceptions retain the prior retry behavior (failed cleanup remains pending without being promoted to process-level interruption).

## Regression coverage

Added three deterministic tests:
1. Pipe disconnect changes connection state then raises KeyboardInterrupt; Job and Worker handles still close, Pipe handle remains quarantined, and retry completes without repeating confirmed closes.
2. Job close raises KeyboardInterrupt after its side effect; Worker handles still close, Job handle remains quarantined, and retry completes without repeating Pipe/Worker close.
3. Shutdown cleanup interruption leaves the host closed to new launches and allows a later shutdown retry to retire the quarantine.

## Verification

- Gateway Service Host suite: 32/32 PASS.
- Python 3.12 compileall (`src tests tools/probes`): PASS.
- Full offline unittest suite: 845/845 PASS, exit code 0 (33.753s).
- Existing CLI argparse diagnostic for invalid action `payment` is known test-output noise; final suite result/exit code determines pass status.

## Scope and limits

No service was started; no Guardian was registered; no SCM, ACL, TPM, system configuration, network, credentials, or trading action was touched. This remains an offline Fake/injected API prototype. Quarantine and retained references are process-local and do not provide persistent recovery after the host process crashes. H2-C remains FAIL/OPEN pending production Guardian ownership and Windows/SCM/IPC validation.
