# H2-C Gateway Cleanup Ordinary Exception Unknown-Outcome Quarantine R2

## Independent audit finding addressed

The prior R1 maintenance loop quarantined the current resource only for `BaseException`. An ordinary `Exception` from a cleanup callback was converted to `confirmed=False` and requeued as retryable. A native `CloseHandle` could already have taken effect before an `OSError`/`RuntimeError` escaped, so a later maintenance pass could close the same numeric HANDLE again. The independent read-only audit also requested fault injection for the `pipe_partial_acquisition` and `pipe_bundle_construction_failed` native Pipe branches.

## Fix

- Any exception raised by a cleanup callback now conservatively marks the current record `handle_alias=True`, appends an unknown-native-outcome reason, retains the resource/API/handle/acquisition references, and prevents future automatic retry.
- For ordinary `Exception`, the record is quarantined and the maintenance pass continues processing independent pending records.
- For non-Exception `BaseException` interruptions, the current record is quarantined, all not-yet-visited records are requeued, in-flight count is reset, and the original interruption is re-raised.
- An explicit callback return value `False` remains a definite failure and is requeued for retry.
- `pipe_token_release_after_close` is a token-only retirement after a prior positively confirmed native close. Its token release exception is locally contained and remains retryable without issuing another native close.

## Regression evidence

Three new side-effect-then-ordinary-RuntimeError tests cover:
1. Job acquisition close callback.
2. `pipe_partial_acquisition` native Pipe close.
3. `pipe_bundle_construction_failed` raw Pipe HANDLE close.

Each verifies the resource is quarantined, acquisition token remains unreleased, a second maintenance pass does not invoke the native close callback again, and the unresolved record remains retained.

- Gateway Adapter tests: 37/37 PASS.
- Python 3.12 compileall `src tests tools/probes`: PASS.
- Full offline platform suite: 808 tests / 34.175s / OK / exit 0.

## Limits

Unknown-outcome quarantine remains in-process only and intentionally retains resources; it is not durable Guardian recovery. The token-only release retry is distinct from native handle cleanup. Tests use injected APIs and do not prove production SCM/Guardian service behavior. No service was registered or started and no SCM, ACL, firewall, TPM, credential, network endpoint, or system configuration was changed. H2-C remains FAIL/OPEN.
