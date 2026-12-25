# H2-C Unresolved Job Token Release Commit Recovery R1

Date: 2026-12-21

## Finding

A read-only review of `retry_unresolved_resource_cleanup()` found a recovery gap for malformed Job factory results. The `job_acquisition` branch closed the native Job HANDLE and then released its `ResourceAcquisition` token. If token release failed before commit, or committed and then raised, the outer generic exception handler converted the record to `handle_alias=True`. That quarantine permanently disabled retry even though native close had already been positively confirmed and only token retirement remained.

## Fix

- After native Job close returns explicit True, transition the unresolved record to `job_token_release_after_close` and retain the acquisition token before attempting release.
- A token-release exception on this committed path preserves the token-only record; it is not reclassified as native HANDLE unknown/alias.
- The new `job_token_release_after_close` branch retries only token retirement. It never calls native Job close again.
- If release committed before KeyboardInterrupt, retry observes `released=True` and retires the unresolved record without repeating release.
- If native close returns explicit False, the original `job_acquisition` record remains retryable. If native close itself raises, the existing unknown-native-outcome quarantine remains fail-closed.

## Regression coverage

- Release fails before commit: first pass closes native Job once and retains token-only recovery record; second pass releases token and clears record without native re-close.
- Release commits then raises KeyboardInterrupt: first pass propagates interruption but preserves token-only record; second pass observes released token and clears record without repeating native close/release.

## Validation

- Gateway Adapter suite: 51/51 PASS.
- Python 3.12 compileall for `src tests tools/probes`: PASS.
- Full offline unittest suite: 833 tests PASS (34.063s, exit 0).
- Tests use Fake/injected APIs and do not establish production Windows/Guardian/SCM behavior.

## Safety boundary

No service was started or registered; no SCM, ACL, firewall, TPM, credentials, network endpoint, system configuration, payment, or trading action was performed. H2-C remains FAIL/OPEN pending independent read-only review and production-boundary work.
