# H2-C Gateway Unresolved Cleanup Interruption Fence R1

## Finding

Review of `Win32GatewayHostAdapter.retry_unresolved_resource_cleanup()` found that it copied `_unresolved` to a local list and cleared the shared list before cleanup. Ordinary `Exception` paths were requeued, but a `BaseException` interruption (for example KeyboardInterrupt after a native side effect) bypassed the requeue and could drop the current resource plus every not-yet-visited resource from the adapter's strong-reference registry. Concurrent maintenance calls also had no single-flight guard for this unresolved-resource pass.

## Fix

- Add `_unresolved_cleanup_lock` and serialize unresolved-resource maintenance. A concurrent caller does not run a second pass; it receives a remaining-count snapshot instead.
- Track `_unresolved_cleanup_inflight` so the remaining count includes resources temporarily held by the active maintenance pass.
- On `BaseException`, conservatively classify the current resource's native outcome as unknown, set `handle_alias=True` so future maintenance never retries its potentially irreversible native operation, preserve its strong reference, requeue every not-yet-visited record, reset in-flight accounting, and re-raise the original interruption.
- Ordinary explicit cleanup failures retain the existing retryable behavior. Confirmed cleanup continues to retire the token only after success.

## Regression evidence

- Fault injection performs a simulated native close side effect and then raises `KeyboardInterrupt`; current resource is retained as non-retryable unknown, and later pending resource is requeued and can still be cleaned on the next pass.
- Deterministic concurrent test blocks one cleanup callback; second maintenance invocation returns without entering the callback again, reports the in-flight resource in remaining count, and the first pass retires it once.
- `test_windows_gateway_host_adapter.py`: 33/33 PASS.
- Python 3.12 compileall `src tests tools/probes`: PASS.
- Full offline platform suite: 802 tests / 34.108s / OK / exit 0.

## Limits

Unknown native outcome resources remain retained and are not automatically retried; this intentionally favors handle safety over reclamation. The accounting and quarantine remain in-process only and do not survive process termination as a durable Guardian ledger. This is Fake/injected API regression evidence, not production SCM/Guardian service proof. H2-C remains FAIL/OPEN. No service was registered or started; no SCM, ACL, firewall, TPM, credential, network endpoint, or system configuration was changed.
