# H2-C Gateway Job Close Outcome Unknown Quarantine R1

## Finding

The Gateway Adapter's Job close path called `job.close_handle_confirmed()` and caught only ordinary `Exception`. A `BaseException` interruption after the native `CloseHandle` side effect could leave the Job wrapper's numeric handle unchanged and the adapter would retain the Job. A later `close_job()` retry could issue `CloseHandle` again against a handle value Windows may already have recycled. This is the Job Object analogue of the previously fixed Pipe close-outcome-unknown finding.

## Fix

- Add adapter-owned `_job_close_unknown` set.
- `close_job()` checks this set before accessing the Job and returns False without invoking native close for an unknown handle.
- Any `BaseException` from `close_handle_confirmed()` adds the handle to the unknown set and is re-raised; the Job object, adapter registry entry, and ResourceAcquisition token remain strongly retained and unreleased.
- An explicit native `False` remains a definite failure and retains the existing retry path.
- A confirmed `True` retains the existing retirement order: remove adapter registry entries, then release the adapter-owned acquisition token.

## Regression evidence

- Fault injection performs a simulated Job native-close side effect and then raises `KeyboardInterrupt`.
- The test verifies the first call propagates the interruption, the Job remains registered, the acquisition token remains unreleased, and a later `close_job()` returns False without a second native close.
- `test_windows_gateway_host_adapter.py`: 34/34 PASS.
- Python 3.12 compileall `src tests tools/probes`: PASS.
- Full offline platform suite: 803 tests / 34.594s / OK / exit 0.

## Limits

This is an in-process quarantine marker. It does not prove whether the Job handle was closed and does not provide durable cross-process reconciliation. The marker intentionally prevents automatic retry until an independent ownership/reconciliation mechanism exists. Tests use injected Fake APIs; no production SCM/Guardian service was started or changed. H2-C remains FAIL/OPEN. No SCM, ACL, firewall, TPM, credentials, network endpoint, or system configuration was changed.
