# H2-C Guardian Epoch Field Split Migration Design r1

Status: OwnerStore/TPM owner_generation schema migration implemented in offline code; Host/IPC provenance remains unresolved and no production runtime activation.
Owner: chat11 mainline engineering. Independent review: chat5 read-only.

## 1. Problem statement

The current code uses `guardian_epoch` for two incompatible concepts:

- `GuardianOwnerStore.OwnerRecord.guardian_epoch`, its SQLite INTEGER columns, and `GuardianTpmOwnerGenerationCoordinator` are compared to a TPM NV counter. This is the monotonic owner-generation number.
- `GuardianOwnerLease.guardian_epoch`, `GuardianServiceHostReport.guardian_epoch`, and `GuardianRpcResponse.guardian_epoch` are 32-character lowercase hexadecimal identifiers. They are not TPM counter values. Their exact provenance must be traced before assigning a new name.
- `AuthorizationTicketClaims.owner_epoch` and `AuthorizationBinding.owner_epoch` are positive integers and currently bind the TPM-backed owner counter.
- `guardian_instance_id` already exists independently in OwnerStore and Ticket claims. `owner_instance_id` is another distinct per-acquisition identifier.

A single field name must never carry both an instance identifier and a monotonic counter.

## 2. Canonical vocabulary

After migration, use these separate fields:

- `guardian_instance_id`: 128-bit random lowercase hex identifier for one Guardian process incarnation. It is generated at process startup and bound to the live process identity (service SID, PID, creation FILETIME). It changes on process restart.
- `owner_generation`: positive integer from the TPM NV monotonic counter. It advances for each successful owner-generation acquisition; skipped values are permitted after uncertain/failed persistence. It must never be reconstructed from a database value alone.
- `owner_instance_id`: 128-bit random identifier for one concrete owner acquisition. It is not a process ID, Guardian instance ID, or generation number.
- `lease_id`: only introduce this field if source tracing proves the existing 32-hex Host value is an opaque lease token distinct from `guardian_instance_id`. Do not invent or alias it before provenance is established.

No public `guardian_epoch` compatibility property or dual-meaning alias is allowed after migration.

## 3. Source-provenance gate for Host's 32-hex value

Source tracing completed: the 32-hex Host value currently has only a FakeLease producer in `tests/test_guardian_service_host.py`; no production OwnerLease provider or listener transport implementation exists. It is therefore not safe to map it to `guardian_instance_id` or `lease_id`. Keep Host NOT READY until a trusted production provider establishes provenance. The IPC response field is also a data-only DTO field with no production response producer/transport.

- If the value is generated once per Guardian process and matches the `guardian_instance_id` in the same authenticated process identity, rename it to `guardian_instance_id`.
- If it is generated per lease/acquisition and differs from the process instance ID, retain it only as a separately documented `lease_id` with an explicit lifetime and equality rules.
- If provenance is missing or conflicting, reject the lease and keep the Host not-ready. Never infer the mapping from the 32-hex format alone.

## 4. Module/API changes

### OwnerStore and TPM coordinator

- Rename `OwnerRecord.guardian_epoch` to `owner_generation`.
- Rename `guardian_owner_state.guardian_epoch` and `guardian_owner_instances.guardian_epoch` SQLite columns to `owner_generation` using a new component migration (next migration version, expected v3 after existing migrations are verified).
- Update all CAS predicates, expected values, release-intent/quarantine APIs, owner-history inserts, and returned records.
- Update `GuardianTpmOwnerGenerationCoordinator` prior-record checks and Store calls to use `owner_generation`; TPM counter comparison remains exact and integer-only.
- Migration must preserve the integer values exactly; it is a semantic column rename, not a counter reset or reprovisioning. Unknown schema/checksum or partial migration fails closed. Never update SQLite global `PRAGMA user_version`.

### Guardian Service Host and lease contract

- Replace the ambiguous lease protocol with explicit `guardian_instance_id` and `owner_generation`, plus `owner_instance_id`.
- Listener startup receives an immutable typed lease context containing those values; it must validate exact types and identifiers before accepting.
- Host reports expose the same explicit values. If provenance establishes a distinct lease token, include separately named `lease_id` and test its lifecycle.
- Owner fence checks must compare all three values against the currently held lease; a matching instance ID alone does not prove current ownership.

### IPC wire contract

- Bump `PROTOCOL_MAJOR` from 1 to 2 because the exact response schema and identity semantics change.
- `GuardianRpcResponse` v2 requires `guardian_instance_id` and positive integer `owner_generation`; remove `guardian_epoch` from v2 JSON. Keep `owner_instance_id` only if the response contract needs to expose the acquisition identity; otherwise keep it internal.
- Exact-field parsing rejects v1 `guardian_epoch`, missing v2 fields, unknown fields, booleans masquerading as integers, zero/negative generations, and mixed-version payloads.
- Handshake transcript binds Guardian process identity and the selected major/minor version. Minimum accepted major is 2. No v1 fallback, silent translation, or downgrade path is allowed.
- Old clients/listeners fail with `VERSION_UNSUPPORTED` before any ticket consumption or dispatch intent creation.

### Authorization ticket

- Rename `owner_epoch` to `owner_generation` in `AuthorizationTicketClaims` and `AuthorizationBinding`.
- Keep `guardian_instance_id` separately bound; also retain Guardian SID/PID/creation FILETIME, Gateway identity, session ID, connection binding, operation, handler, capability, payload digest, policy fingerprint and resource identity.
- Add an explicit ticket format/schema version (v2) to the canonical signed representation and strict codec. The version is included in the signature input and persisted metadata.
- Old tickets signed over `owner_epoch` are not accepted by v2 verifier. Do not attempt dual canonicalization or compatibility verification.
- Ticket consumption remains unavailable to Gateway/Agent/Make until the trusted Guardian Dispatcher constructs the binding from the live authenticated pipe, Guardian process, handshake, and Owner Lease context.

## 5. Migration ordering and gates

1. Keep the r4 authorization provisioning fix checkpoint immutable until chat5 completes independent review.
2. Complete provenance tracing for Host's 32-hex value and record a definitive decision (`guardian_instance_id` or distinct `lease_id`).
3. DONE in the current offline code change: OwnerStore component migration v3 renames both TPM-counter columns and the OwnerRecord/TPM coordinator API to `owner_generation`; integer values are preserved. Run old-schema migration, checksum, CAS, quarantine, and TPM Fake contract tests.
4. Migrate Host/Lease/listener interfaces with no compatibility alias; test identity mismatch and stale-generation fencing.
5. Implement IPC v2 exact DTO and handshake negotiation; reject all v1 peers and downgrade attempts.
6. Implement ticket v2 claims, codec, canonical signature versioning, ledger migration and replay/consumption tests. Old-format tickets must fail closed.
7. Only after independent review of these changes, and only after external DB rollback/ACL protections are implemented and reviewed, design the atomic ticket-consumption + PREPARED dispatch-intent transaction.

## 6. Required test matrix

- OwnerStore old-schema migration preserves every integer value and migration checksum; rerun is idempotent; unknown/partial schema fails closed.
- TPM coordinator uses only `owner_generation`; no path accepts a process-instance ID as a counter.
- Host rejects missing, malformed, mismatched, or stale Guardian instance/generation/owner instance values.
- Listener cannot start with a partial lease context; every owner assertion checks current generation.
- IPC v2 round-trip is canonical; old `guardian_epoch` JSON, v1 peers, mixed fields, bool/int confusion and downgrade are rejected.
- Handshake transcript binds Guardian instance ID and selected v2 protocol.
- Ticket v2 canonical bytes and digest include explicit format version, guardian instance ID and owner generation; v1 ticket signatures cannot verify under v2.
- Replay and one-time consumption remain atomic; no dispatch is added in this migration.
- Static scan finds no ambiguous `guardian_epoch` use in active H2-C interfaces; any occurrence must be an explicit legacy-migration rejection or historical documentation reference.

## 7. Non-goals and production boundary

This design does not implement TPM/CNG, SCM, Named Pipe transport, Guardian process isolation, NTFS ACL, database/WAL/SHM protection, external anti-rollback anchor, Ticket cryptography, Dispatcher, or dispatch-intent execution. It does not start services or enable any production worker. Fake tests prove only the contracts they exercise.

The SQLite whole-database rollback finding remains a separate P1 production blocker. The Epoch rename does not solve rollback, same-account file replacement, or same-process adversarial code.


## 2026-12-20 OwnerStore/TPM generation rename implementation note

- OwnerStore component migration v3 renames `guardian_owner_state.guardian_epoch` and `guardian_owner_instances.guardian_epoch` to `owner_generation` using transactional SQLite column renames; no integer values or TPM NV counter are reset.
- `OwnerRecord`, TPM coordinator comparisons, Store CAS arguments, release-intent and quarantine APIs now use `owner_generation` / `expected_db_generation`.
- Migration v3 has a stable checksum, preserves SQLite global `PRAGMA user_version`, and rejects mixed/partial old/new column layouts.
- Host `GuardianOwnerLease.guardian_epoch` remains deliberately unmapped: source tracing found only a test FakeLease and no production provider. IPC `GuardianRpcResponse.guardian_epoch` likewise has no production transport producer. These interfaces remain OPEN and cannot be treated as authenticated runtime identity.
- This migration is an offline schema/API semantic correction only. It does not solve r5 raw SQLite writes, whole-database rollback, Guardian service SID/ACL, reparse-point races, or real TPM/SCM/IPC implementation.


## Migration v3 checksum audit correction

- The v3 prose descriptor is corrected to `guardian_epoch -> owner_generation`. The previously published v3 checksum is frozen unchanged as a legacy compatibility marker; it is not represented as a digest of the actual DDL. Existing databases remain readable without checksum rewrite.
- Future migration versions must hash a versioned canonical manifest of exact ordered DDL/operations plus pre/post schema expectations. A prose summary alone is insufficient.
- Formal tests now include a genuine legacy-column-layout fixture carrying only a v1 migration marker, distinct state/history integer values, and a forced interruption after the first ALTER TABLE to prove transactional rollback.
