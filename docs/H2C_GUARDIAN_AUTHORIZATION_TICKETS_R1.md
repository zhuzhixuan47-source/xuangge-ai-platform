# H2-C P0-E Guardian Authorization Tickets / Key Custody / Durable Nonce r1

## Scope and status

This is an offline contract plus SQLite persistence implementation. It does not activate the Guardian service, create IPC, or execute a request. The module is not yet integrated into the Guardian request dispatcher or owner-thread command queue.

Files:
- src/xg_platform/guardian_authorization.py
- tests/test_guardian_authorization.py

## Authorization ticket claims

A signed ticket binds all of the following:
- ticket ID, request ID, issuer ID and fixed Guardian audience;
- authenticated Gateway service SID, PID and process creation FILETIME;
- authenticated handshake session ID and trusted pipe connection binding ID;
- exact operation, static handler ID and capability;
- canonical payload SHA-256 and policy fingerprint;
- resource type and resource ID;
- UTC issue and expiry timestamps (maximum lifetime 300 seconds);
- 256-bit one-time nonce.

There is no caller-controlled approved=true claim. The approval authority is a separate trusted process/workflow; only that authority may call the issuer after its own policy and explicit approval checks. Gateway, Agent and Worker code must not hold the signing key or issuer interface.

## Issuance, verification, consumption and revocation

1. The approval issuer obtains the current ACTIVE key ID from the protected key provider, signs canonical claims through that provider, and registers the ticket in SQLite before returning it.
2. Guardian derives AuthorizationBinding from the already authenticated pipe peer and validated request DTO. It must not derive PID/SID/session/connection from untrusted JSON.
3. Guardian verifies the ticket signature and key status. ACTIVE and VERIFY_ONLY keys may verify; REVOKED or UNKNOWN keys fail closed.
4. Under one BEGIN IMMEDIATE transaction, Guardian checks immutable issuance metadata, ticket revocation, key revocation, expiry, persisted clock high-water mark, and request/ticket/nonce uniqueness; then it atomically inserts the consumption and append-only audit event.
5. Only CONSUMED authorizes the first dispatch. ALREADY_CONSUMED is query-only: query the prior durable request state and never start a second execution. An ambiguous DB commit must not authorize work; keep Guardian fenced and reconcile by the same request ID.
6. Ticket revocation and key revocation are serialized against consumption in the same SQLite database. Key revocation is durably recorded in Guardian first, then the provider is asked to revoke the signing key. Any uncertain result must fence Guardian.
7. Key rotation is delegated to the protected provider. New tickets use the new ACTIVE key; old keys may remain VERIFY_ONLY only for verification of still-live tickets. Revocation overrides VERIFY_ONLY immediately.

The same ledger implements the P0-D DurableHandshakeReplayRegistry.consume_once(). Handshake replay tuples are inserted under BEGIN IMMEDIATE with a composite primary key. Cross-thread and cross-process races admit exactly one winner; records are append-only and survive process restart.

## Key custody model

The protocol exposes only key IDs, signing, verification, status, rotation and revocation operations. It has no private-key export API.

Production choices must be reviewed on the target Windows image:
- Preferred for the approval signing key: a TPM-backed, non-exportable CNG Key Storage Provider key, ACL-limited to the dedicated approval authority service identity.
- DPAPI may protect ancillary local secret blobs or configuration, but DPAPI-protected bytes on disk are not equivalent to a non-exportable hardware-backed signing key. Do not treat an ordinary file, environment variable, Gateway config or SQLite field as key custody.
- Guardian receives only the verification capability/public key material it needs, or a provider handle constrained to verify-only use. Gateway and Workers receive neither signing nor key-management capability.
- If the required protected provider, service identity, ACL or TPM capability is unavailable or ambiguous, authorization stays NOT READY. No plaintext-file or software-key fallback is permitted.

No algorithm is selected or implemented here. The production provider must use a reviewed standard construction and encoding, domain separation, strict key IDs, safe signature verification, rotation and revocation semantics. Do not invent a home-grown MAC or signature format.

## Persistence and failure model

Tables include handshake replay tuples, immutable issued-ticket metadata, append-only ticket/key revocations, immutable ticket consumptions, append-only audit events and a component-specific schema marker. The module deliberately does not change SQLite's global user_version.

SQLite uses FULL synchronous mode, foreign keys, busy timeout and BEGIN IMMEDIATE for mutations. The persisted UTC high-water mark detects ordinary wall-clock rollback while the database itself remains intact.

Important non-claim: SQLite persistence alone does not prevent an attacker from restoring an older whole-database backup. A rollback could resurrect a consumed nonce/ticket or remove revocation state. Production must protect the database ACL and backup/restore process and bind the authorization-ledger generation or digest to an independent TPM monotonic anchor / independently protected append-only ledger. If that anchor is unavailable, changed, rolled back or uncertain, Guardian must quarantine and remain NOT READY. The UTC high-water mark is not a trusted time source and cannot defeat simultaneous DB rollback.

Handshake replay entries are currently retained indefinitely; production needs a bounded retention design that cannot reopen replay windows. No automatic deletion is implemented.

## Tests

Dedicated tests cover ticket claim validation, Guardian audience, maximum TTL, exact authenticated-context binding, signature/key status, key rotation/revocation contracts, ticket revocation, unique ticket/request/nonce registration, single-use consumption, idempotent query-only duplicate handling, restart persistence, clock rollback, append-only triggers, and multi-thread/multi-process replay races.

Fake key provider tests only validate orchestration. No real CNG, TPM, DPAPI, HSM, cryptographic algorithm or private key is implemented. No real service, pipe, API, worker or external write is invoked.

## Remaining production blockers

- Real approval authority and its independent authentication/policy/approval workflow.
- Reviewed cryptographic provider and TPM-backed non-exportable key custody.
- Real Guardian-only database ACL, backup rollback detection and independent TPM-anchored ledger generation.
- Integration of ticket verification/nonce consumption into authenticated Guardian IPC dispatch and owner-thread authorization boundary.
- Real Windows service/pipe identity, connection binding and end-to-end crash/restart/fault acceptance.


## P0-E P1 audit remediation delta (r2 implementation follow-up)

### SID-only authentication removal
- Removed the public authenticate_client_service_sid() helper. A thread-token SID alone is not a Gateway peer identity.
- capture_client_claims() is explicitly a token-capture primitive only; its output must not authorize a peer or request.
- The only accepted peer-authentication result remains authenticate_bound_gateway_peer(), which requires the same live BoundPeerProcess, pipe handle, process identity, and connection generation before and after impersonation.
- Production dispatch must consume AuthenticatedPipePeer; it must never accept raw token claims as an authenticated identity.

### Guardian instance and owner generation binding
- Ticket claims and AuthorizationBinding now additionally bind Guardian service SID, PID, process creation FILETIME, Guardian instance ID, and owner epoch.
- These values must come from the trusted Guardian service identity and current Owner Lease, never from Gateway JSON or caller-supplied request fields.
- A ticket issued for an earlier Guardian process instance or owner epoch cannot be replayed against a later Guardian generation.

### Trusted time boundary
- Removed per-request now= overrides from ticket verification/consumption and revocation APIs.
- The ledger obtains time internally from its configured clock. Clock injection is a trusted composition/test seam only; request DTOs and Gateway callers have no clock override.
- The persisted high-water check still only detects wall-clock rollback while the database state remains intact. It is not a trusted external time source and does not defeat whole-database rollback.

### SQLite schema tamper detection and connection restrictions
- Ledger-owned SQLite connections install an authorizer denying DDL, trigger/table drops, ALTER, ATTACH/DETACH and writable-schema/journal-mode PRAGMA changes.
- Required append-only triggers are checked at connection open and again inside BEGIN IMMEDIATE before security-sensitive mutations. Missing triggers cause fail-closed AuthorizationError; the ledger does not silently recreate them during an operation.
- Regression test reproduces the audited attack: consume a ticket, use a separate raw SQLite connection to DROP the consumption trigger and DELETE the consumption row, then attempt the same ticket again. The ledger detects the missing trigger and refuses the request instead of returning CONSUMED.
- This is tamper detection and defense-in-depth, NOT a security boundary against a process/account that can directly open or replace the database. A same-SID attacker can use raw SQLite, replace triggers, restore an older database/WAL, or modify files outside the ledger connection. Production still requires Guardian-only NTFS ACLs for the DB, WAL, SHM and containing directory; isolated service identity; protected backup/restore; and an independent TPM monotonic anchor or external append-only ledger. No ACL changes were made in this offline patch.

### Verification status
- Focused impersonation + authorization tests: 47/47 PASS.
- Python 3.12 warnings-as-errors compileall: PASS.
- Full offline platform suite: 672/672 PASS.
- Independent TEMP extraction: 108/108 entries; compileall PASS; full 672/672 PASS; ZIP CRC PASS; no runtime data or sensitive entries.
- The SID-only helper and caller-supplied request-time paths are removed. Missing-trigger tampering is detected and fences ledger operations. The broader raw-database tampering threat remains OPEN until Guardian-only Windows ACLs, an isolated service identity, protected backup/restore and an independent rollback anchor are implemented.

## 2026-12-20 P1 remediation: exact trigger definitions and PRAGMA lockdown

- Replaced trigger-name-only validation with an exact expected trigger set and per-trigger SQL-definition comparison. The check covers all 12 required append-only/immutability triggers, their target table, UPDATE/DELETE event, and RAISE(ABORT, ...) body.
- Schema validation now runs immediately after ledger schema initialization, on every non-provisioning connection open, and again inside each security-sensitive write transaction. Missing, extra, or same-name altered triggers fail closed; the ledger does not auto-repair a tampered trigger during an authorization operation.
- The SQLite authorizer now denies every PRAGMA statement on ledger-owned runtime connections. The fixed connection settings (busy_timeout, foreign_keys=ON, synchronous=FULL) are applied before installing the authorizer. The ledger has no runtime PRAGMA dependency, so there is no runtime allowlist.
- Added regression coverage for same-name no-op trigger substitution and attempts to change/read foreign_keys, synchronous, user_version, trusted_schema, locking_mode, journal_mode and writable_schema.
- Focused authorization suite: 27/27 PASS; Python 3.12 warnings-as-errors compileall PASS; full platform offline suite 674/674 PASS. The packaged checkpoint was independently extracted to TEMP; independent warnings-as-errors compileall PASS and independent full suite 674/674 PASS (exit code 0).
- Security boundary remains unchanged: raw external SQLite connections and any same-account principal with database/WAL/SHM/directory write access can still replace the database or restore an older snapshot. Exact trigger validation detects schema substitution at startup/operation boundaries but is not an OS file-security boundary and does not prevent a fully coherent DB rollback. Production still requires a dedicated Guardian service identity, NTFS ACL protection for DB/WAL/SHM and directory, protected backup/restore, and an independent TPM monotonic anchor or external append-only ledger. This patch does not close those production blockers.


## 2026-12-20 P0-E provisioning/reopen fail-closed??

- Ledger????????`os.open(O_CREAT|O_EXCL)`????????????????????????????schema provisioning?
- ???????????/?SQLite??????????????????12?trigger?????SQL??????schema metadata?????`CREATE TABLE IF NOT EXISTS`?`CREATE TRIGGER IF NOT EXISTS`??????
- ?????????12?trigger?????`CREATE`????????????trigger??????provisioning??????????????????????????????
- ?????????replay trigger???replay?????????????trigger?12???trigger??????????????????????????????????
- `:memory:`???????????Ledger???????????????
- ??????Ledger??????????trigger??????raw???DB/WAL/SHM???????????Guardian??????/NTFS ACL???TPM/???????


## 2026-12-20 P0-E SQLite database path identity pin r1

- ????5 r4?????P1??TOCTOU?????O_EXCL?????fd??????SQLite?
- ??Windows??`_WindowsDatabasePathPin`???`CreateFileW`??`CREATE_NEW`?`OPEN_EXISTING`?desired access?GENERIC_READ|GENERIC_WRITE?share mode?FILE_SHARE_READ|FILE_SHARE_WRITE??????DELETE???native handle?Ledger??????????????
- SQLite??pin?????????????Windows????pin??????rename/replace/delete?Ledger??`close()`??pin?`__del__`???????
- ?Windows????fail closed????????????????Guardian???Windows???????????????????????????/???????
- ??Windows?????Ledger??????????`os.replace`????????????Ledger???????
- ???????????/?????????raw SQLite??????DB????????????????????????????????????????????Guardian????SID/NTFS ACL???TPM NV/???????


## 2026-12-20 P0-E database path pin lifecycle hardening r2

- `GuardianAuthorizationLedger.close()` now takes the same re-entrant ledger lock used by ticket/replay operations. It waits for an in-flight public operation to leave its critical section before releasing the Windows path pin.
- The ledger is marked closed before pin release; subsequent `_connect()` calls fail closed. If `CloseHandle` fails, the ledger remains closed and retains the pin object so a later `close()` can retry.
- `_WindowsDatabasePathPin.close()` serializes concurrent close attempts, checks the Win32 `CloseHandle` Boolean result, and clears its handle only after confirmed success. Failure raises `AuthorizationError` with the Win32 error code rather than silently discarding handle state.
- Regression tests cover close waiting on the ledger lock, post-close operation rejection, and injected `CloseHandle` failure followed by successful retry.
- This is Python-process lifecycle coordination, not protection against arbitrary same-process code, process termination, raw SQLite writes, database rollback, or malicious parent-directory reparse-point races. Parent-directory reparse-point hardening remains OPEN and requires a separately reviewed Windows handle-relative path strategy.
- No Guardian service SID/NTFS ACL, TPM NV anchor, SCM service, Named Pipe, real key provider, dispatcher integration, or production service was enabled.
