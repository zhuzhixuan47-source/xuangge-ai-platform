# H2-C Job Factory Partial Token Transfer Quarantine R1

Date: 2026-12-21

## Finding

Review of `create_kill_on_close_job()` found that when a Job factory raised after native allocation and exposed a partial `ResourceAcquisition`, the adapter attempted to transfer ownership to `adapter` but swallowed transfer exceptions. It then queued the token as an ordinary retryable `job_acquisition` with `handle_alias=False`. Maintenance could therefore close a native Job HANDLE while the token's owner transfer had failed and ownership provenance remained untrusted. The recovery path could also discard an unreleased token when its owner was not `adapter`.

## Fix

- Attempt ownership transfer only when the partial token is not already adapter-owned.
- Catch any `BaseException` from transfer and first enqueue a strong-reference `job_invalid_acquisition` record with `handle_alias=True`.
- A failed transfer is never sent through automatic native close or token release; the record remains quarantined for an authoritative owner/reconciliation path.
- Ordinary successful transfer preserves the existing `job_acquisition` recovery behavior.
- Non-Exception interruptions are re-raised only after the quarantine record is committed; ordinary transfer failures raise a clear `GatewayHostError`.

## Regression coverage

Injected a factory failure carrying a partial token whose transfer callback raises RuntimeError. The test confirms:
- exactly one transfer attempt;
- unresolved record is `job_invalid_acquisition` with `handle_alias=True`;
- both resource and acquisition references point to the original token;
- maintenance leaves the token unreleased and does not call native Job close.

## Validation

- Gateway Adapter suite: 52/52 PASS.
- Python 3.12 compileall for `src tests tools/probes`: PASS.
- Full offline unittest suite: 834 tests PASS (34.098s, exit 0).
- Tests use Fake/injected APIs and do not establish production Windows/Guardian/SCM behavior.

## Safety boundary

No service was started or registered; no SCM, ACL, firewall, TPM, credentials, network endpoint, system configuration, payment, or trading action was performed. H2-C remains FAIL/OPEN pending independent read-only review and production-boundary work.
