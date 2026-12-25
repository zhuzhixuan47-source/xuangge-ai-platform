# H2-B Guardian Persistent Ledger r2 — evidence-gated recovery and atomic capacity

## Scope

This increment repairs the four H2-B Ledger r1 independent-audit blockers. It remains an isolated offline persistence component. It is not connected to `GatewayServiceHost`, Worker launch, production execution, Windows SCM, or any real OS resource lifecycle. No runtime database is created.

## 1. Structured trusted OS adapter evidence

- `confirm_resource_closed()` now requires an `OSAdapterEvidence` record authenticated with HMAC-SHA256 under a trusted adapter key explicitly supplied to the ledger instance. The signed canonical payload binds adapter ID, request ID, recovery generation, evidence kind, observed value, observation time, and nonce.
- The ledger verifies adapter trust, signature, request identity, resource kind, current generation, and exact `CLOSED` observation before it may write a resource confirmation.
- Resource confirmation is accepted only in `TERMINATION_CONFIRMED` or `UNKNOWN_QUARANTINED`; PREPARED/CONTAINED/AUTHORIZED/STARTED/COMPLETING/ABORTING are rejected. Evidence nonce is unique per adapter in the evidence table to prevent replay.
- Evidence payload/signature/key are not persisted; only an evidence digest and metadata are recorded. The test signing helper models a trusted adapter. Production key storage, adapter process isolation, key rotation and IPC authentication remain unimplemented and are explicit blockers; a caller-controlled key must never be treated as trusted production evidence.

## 2. Restart recovery generation

- A durable `guardian_meta.recovery_generation` increments atomically on every restart reconciliation pass.
- Every non-CLOSED request is moved/kept in `UNKNOWN_QUARANTINED`, bound to the new generation, and all prior resource flags are reset. `worker_identity_generation` is invalidated. Old-generation evidence is rejected.
- Repeated recovery increments generation again and requires fresh evidence again; no prior confirmation can be reused. Capacity remains reserved while a row is non-CLOSED.

## 3. Worker identity reconciliation

- First-time Worker identity may be recorded in PREPARED/CONTAINED under the original creation flow.
- In `UNKNOWN_QUARANTINED`, adding Worker PID + creation identity requires signed `worker_identity` evidence for the current recovery generation, and the signed observed value must exactly match the supplied identity.
- Conflicting identity remains immutable/rejected. Existing identity is marked stale after restart until current-generation reconciliation is recorded.

## 4. Atomic capacity reservation

- `GuardianLedger(..., max_active_requests=N)` persists and pins a positive capacity limit in `guardian_meta`; reopening with a different limit fails closed.
- `prepare()` uses one `BEGIN IMMEDIATE` transaction to check the count of all non-CLOSED reservations, enforce the capacity limit, insert the PREPARED request, and append its initial event. There is no separate count-then-insert window. Idempotent exact replay returns the existing row without consuming another slot; conflicting replay rejects.
- Capacity is released only by the atomic `close_if_resources_confirmed()` transaction after all four current-generation OS evidence flags are present and Worker identity, when known, has been reconciled for the current generation.
- Multi-process tests use independent spawned Python processes against the same SQLite file to verify the configured limit and request-id uniqueness.

## Additional hardening and tests

- Every compare-and-swap UPDATE checks `rowcount == 1`; mismatch raises and rolls back.
- SQLite event failure tests prove both PREPARED reservation and state transition roll back atomically.
- Database open errors propagate; no fallback or capacity bypass.
- r1 schema migration adds generation fields, initializes durable metadata, and the next recovery invalidates old r1 resource flags.
- Tests cover early confirmation with otherwise valid signature, untrusted/tampered evidence, stale generation, quarantine Worker identity without proof, replay-resistant nonce, multi-process same-ID race, multi-process capacity race, capacity exhaustion/release, DB failure, CAS/event rollback and r1 migration.

## Files

- `src/xg_platform/guardian_ledger.py`
- `tests/test_guardian_ledger.py`
- `docs/H02_GUARDIAN_PERSISTENT_LEDGER_R2.md`

## Non-goals / limitations

- This is not a real Win32 adapter. Tests use synthetic HMAC keys and evidence; it does not prove actual process termination, Pipe/Job closure, handle ownership or Windows kernel state.
- The HMAC key is supplied by caller configuration. Production trust requires a separate Guardian/adapter process boundary, protected key custody, authenticated IPC, service SID/DACL, key rotation and replay/nonce persistence. Do not wire this test authority into production.
- The state transition to `TERMINATION_CONFIRMED` is still an internal lifecycle assertion; production must make that transition itself evidence-backed by a real OS termination observer before any adapter resource-closure claims are accepted.
- No Guardian service, SCM registration, ACL changes, real Worker/Job/Pipe creation, public listener, API credentials, Make execution, trading or payment.
- H2-B broader fault injection, H2-C SCM prototype, H2-D real Win32/SCM acceptance and H2-E independent audit remain open. M-01/H-02 remain OPEN.
