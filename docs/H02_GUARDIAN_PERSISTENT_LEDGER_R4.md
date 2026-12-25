# H2-B Guardian Persistent Ledger r4 ? deferred reconciliation gate release

## Scope

This change addresses only the r3 independent-audit finding: `recover_after_restart()` released `migration_reconciliation_required` immediately after generation rollover and quarantine, before current-generation resource evidence was collected.

## Changes

- `recover_after_restart()` first commits `migration_reconciliation_required=1` in its own durable write, then increments the recovery generation, quarantines every non-CLOSED request, and clears old resource flags and worker-identity generation. If the recovery transaction fails or the process crashes, the committed gate remains `1`. Recovery never releases the gate.
- `close_if_resources_confirmed()` accepts the gate in either valid state but still requires the request's four resource flags and four persisted evidence records for the exact request ID, resource kind, and current generation. When the gate is `1`, the caller supplies a complete four-resource evidence bundle. The ledger verifies and stores all four proofs, updates all four resource flags, performs the RESOURCES_CLOSED and CLOSED CAS transitions, writes the events, and conditionally releases the gate in one `BEGIN IMMEDIATE` transaction.
- In that same close transaction, after the request reaches CLOSED, the ledger counts all non-CLOSED reservations. Only when the count is zero does it set the gate to `0`. If other requests remain quarantined or unreconciled, the gate remains `1` and new request reservations are blocked. Exact idempotent replay of an already-reserved request remains available.
- Existing idempotent replay of an already-reserved identical request remains available while the gate is closed; conflicting replay remains rejected.
- Any missing proof, failed evidence verification, SQL error, event insertion failure, CAS failure, or transaction rollback leaves the gate at `1` and the request active. The final close event and gate release are in the same transaction. Earlier per-resource confirmation calls may stage evidence, but they cannot release the gate; the final four-proof bundle is reverified and persisted atomically with closure.
- Added regression coverage for: gate remaining `1` after recovery with no new evidence; persistence across Ledger reopen; gate remaining `1` after a partial/missing proof; recovery transaction failure after the gate is committed; multi-request reconciliation where closing one request does not release the gate; final request close atomically releases the gate; injected final event failure rolls back final state and gate; no new request is accepted until reconciliation completes.
- Existing r1/r2 migration, L1 signature/nonce, L3 Worker identity, L4 multi-process capacity reservation, CAS, and rollback tests remain in the focused suite.

## Verification

- Guardian Ledger focused tests: **24/24 PASS**.
- Full offline unittest suite: **415/415 PASS**, 0 failures, 0 errors.
- Main checkout `compileall -q src tests`: PASS.
- Independent ZIP extraction, `compileall`, and full suite are to be independently rechecked by chat5.

## Changed files

- `src/xg_platform/guardian_ledger.py`
- `tests/test_guardian_ledger.py`
- `docs/H02_GUARDIAN_PERSISTENT_LEDGER_R4.md` (new)

## Production boundary ? unchanged and not satisfied

- HMAC keys remain injected offline test keys; this is not a production trust root, protected key storage, independent OS adapter process, or authenticated IPC.
- `TERMINATION_CONFIRMED` remains an internal ledger state and is not bound to a real Win32 termination observer; it does not prove that Windows resources actually terminated or closed.
- No production Worker startup/execution integration, Guardian process, SCM service installation/start, real Worker/Job/Pipe creation, ACL/firewall/port changes, public exposure, real API, Make execution, trading, or funds action was performed.
- H2-B awaits chat5 r4 independent review. M-01/H-02 remain FAIL/OPEN; W-04 remains NOT IMPLEMENTED; W-13 remains NOT TESTED; W-14 remains NOT CLOSED.
