# H2-C Job Close Token Retirement Recovery R1

Date: 2026-12-21

## Finding

A read-only review of `Win32GatewayHostAdapter.close_job()` found that the old implementation removed the Job and its acquisition token from `_jobs` / `_job_acquisitions` immediately after native close confirmation, then called `acquisition.release("adapter")`. If token release failed before commit, the adapter had already discarded both recovery references. If release committed and then raised (for example, KeyboardInterrupt), the same ordering also left no registry record from which a retry could complete retirement.

## Fix

- Added monotonic per-handle `_job_close_committed` state.
- After `close_handle_confirmed()` positively returns True, record native-close commit before attempting token release.
- Keep Job and acquisition references in both registries until token release is confirmed or already committed.
- If release raises an ordinary Exception before commit, return False while retaining the native-close commit; retry skips native close and retries only token retirement.
- If release commits and then raises BaseException, preserve the registries and commit marker; retry observes `released=True`, skips duplicate release and native close, and completes registry retirement.
- Unknown native-close outcomes remain quarantined by the existing `_job_close_unknown` fence.

## Regression coverage

- Token release fails before commit: retry performs token-only retirement; native close is called exactly once.
- Token release commits then raises KeyboardInterrupt: retry completes registry retirement without repeating native close or token release.
- Existing Job close failure, native close unknown, and acquisition ownership tests remain passing.

## Validation

- Gateway Adapter suite: 48/48 PASS.
- Python 3.12 compileall for `src tests tools/probes`: PASS.
- Full offline unittest suite: 830 tests PASS (33.267s).
- Tests use Fake/injected APIs; they do not establish production Windows Guardian/SCM behavior or crash-persistent recovery.

## Checkpoint scope and safety boundary

The checkpoint contains only the modified adapter source, its focused test file, and this report. No service was started or registered; no SCM, ACL, firewall, TPM, credentials, network endpoint, system configuration, payment, or trading action was performed. H2-C remains FAIL/OPEN pending independent read-only review and production-boundary work.
