# H2-C Guardian Authorized Dispatch Design r1

## Status

Design only. No dispatcher is implemented or wired to a live listener. This document defines the next integration boundary after independent review of the P0-C/P0-E audit remediation checkpoint.

## Objective

Create exactly one Guardian-side path from an authenticated Gateway IPC request to an Owner Thread command. No Gateway, Agent, Worker, plugin, Make scenario or alternate local API may invoke an OS-resource handler directly.

## Trusted inputs (must not come from request JSON)

1. AuthenticatedPipePeer:
   - pipe handle and connection generation;
   - Gateway role;
   - service SID, PID, process creation FILETIME;
   - token SID claims captured during bounded impersonation and reverted before dispatch.
2. EstablishedHandshakeContext:
   - transcript-authenticated Gateway and Guardian identities;
   - session ID, both challenges, negotiated protocol version;
   - connection_binding_id from the trusted pipe accept context;
   - handshake state must be ESTABLISHED.
3. GuardianOwnerContext:
   - Guardian service SID, PID, process creation FILETIME;
   - Guardian instance ID;
   - TPM-backed monotonic owner generation counter;
   - owner lease reference and a live assert_current operation.
4. GuardianPolicyContext:
   - active policy fingerprint and server-derived capability;
   - fixed operation-to-handler allowlist;
   - resource ownership and lifecycle policy.
5. TrustedGuardianClock:
   - server-owned clock; never supplied by request DTO or Gateway caller.

## Untrusted request data

GuardianRpcRequest is parsed strictly and bounded. The request supplies only:
- protocol/session/request/message identifiers and request nonce;
- operation enum and handler ID proposal;
- capability proposal;
- canonical JSON payload and payload digest;
- policy fingerprint proposal;
- serialized authorization ticket.

The Gateway-supplied capability, policy fingerprint and handler name are proposals only. Guardian recomputes policy, capability, handler allowlist membership and payload digest. The ticket codec must parse a strict canonical signed-ticket envelope into typed claims; no JSON claim may overwrite trusted connection/Guardian/Owner context.

## Authorization binding

After strict parse and server-side policy resolution, Guardian constructs AuthorizationBinding from:
- Gateway identity from AuthenticatedPipePeer;
- session and connection binding from EstablishedHandshakeContext;
- Guardian SID/PID/creation FILETIME/instance ID from GuardianOwnerContext;
- owner_generation from the currently held TPM-anchored lease;
- request ID, operation, static handler ID and server-derived capability;
- canonical payload SHA-256, server policy fingerprint and exact resource type/ID.

Every field must be compared to the signed ticket. Any missing, stale, malformed or ambiguous field rejects the request. A Guardian instance or owner-generation change invalidates prior tickets.

## Single dispatch pipeline

1. Confirm Guardian host READY and owner lease current.
2. Parse bounded strict GuardianRpcRequest. Reject duplicate JSON keys, unknown fields, native handles/pointers, invalid canonical payload, unsupported version, expired request envelope, or oversized data.
3. Confirm established handshake context belongs to the exact live pipe connection and current Guardian instance.
4. Revalidate BoundPeerProcess liveness and connection generation.
5. Recompute operation, handler, capability, policy fingerprint, resource scope and canonical payload digest from Guardian-owned policy.
6. Decode ticket using a strict, versioned ticket codec and validate signature/key status.
7. Construct the complete AuthorizationBinding from trusted contexts plus recomputed request semantics.
8. Atomically consume ticket/request/nonce and create a durable dispatch intent in the same transaction. The current P0-E ledger does not yet implement the dispatch-intent table; it is a required integration prerequisite.
9. Only a newly consumed ticket with a newly created dispatch intent may attempt Owner Thread submission.
10. Owner Thread performs a second owner-lease assertion and a one-time dispatch-intent CAS before invoking the static handler. It must not accept a handler name outside its immutable allowlist.
11. Persist state transitions and result digest before acknowledging success.
12. Return a data-only GuardianRpcResponse. Never return native handles, pointers, private claims or raw sensitive payloads.

## Duplicate and crash semantics

- A duplicate request whose ticket/request/nonce was already consumed is query-only. It may read the durable dispatch intent/result for the same request ID. It MUST NOT submit a second Owner Thread command.
- Ticket consumption and dispatch-intent creation must be one SQLite transaction. A commit outcome that is unknown does not authorize submission; Guardian enters FENCED/RECOVERY_ONLY and reconciles by the same request ID.
- Dispatch intent states: PREPARED, CLAIMED, RUNNING, COMPLETED, FAILED_NO_EFFECT, UNKNOWN_QUARANTINED.
- PREPARED -> CLAIMED is an atomic compare-and-swap performed by the Owner Thread immediately before handler invocation.
- A process crash after CLAIMED/RUNNING but before a durable terminal result is UNKNOWN_QUARANTINED, not automatically retryable. Recovery must inspect OS resources and prove whether an effect occurred.
- CREATE_REQUEST must have a stable logical resource ID derived/allocated before OS effects and persisted with the intent. Repeated requests cannot create a second OS resource.
- QUERY_REQUEST is read-only and can be safely repeated only if the underlying handler is side-effect-free.
- COMPLETE_REQUEST must use the same resource ID, owner generation and state CAS; duplicate completion returns the recorded state and never repeats close/termination blindly.
- A dispatch intent is not itself proof that an OS resource was created, terminated or closed. Only Guardian-observed native evidence may advance resource lifecycle state.

## Owner Thread boundary

- Dispatcher receives only a private submit capability, not the raw GuardianOwnerThread facade.
- The composition root must not expose Owner Thread submit to Gateway, Agent, plugin, Make or general application code.
- Owner Thread handlers are fixed at construction; caller cannot choose arbitrary callables or import paths.
- Handler execution rechecks owner lease/epoch and dispatch-intent claim on the owner thread immediately before any OS adapter operation.
- Ordinary Python closure encapsulation is not a security boundary against malicious same-process reflection/native code. A separate Guardian process with authenticated IPC is required for adversarial isolation.

## Schema and ledger requirements

The next migration must add:
- guardian_dispatch_intents keyed uniquely by request_id and ticket_id;
- immutable binding digest, handler ID, resource type/ID, owner generation, policy fingerprint;
- append-only transition events with monotonic event sequence;
- terminal result code and result digest, never raw sensitive output;
- uniqueness preventing one ticket/nonce from creating multiple dispatch intents;
- a transaction that inserts ticket consumption and PREPARED intent atomically;
- trigger/authorizer integrity checks plus schema migration checksum;
- a trusted, protected DB handle and explicit failure on unknown COMMIT outcomes.

SQLite alone is not anti-rollback. The dispatch ledger generation/digest must be bound to the independent TPM monotonic anchor or external append-only store before READY.

## Epoch semantics blocker

Existing contracts use inconsistent meanings:
- GuardianServiceHost currently validates lease guardian_epoch as a 32-hex identifier.
- GuardianOwnerStore persists guardian_epoch as an integer TPM counter.
- GuardianRpcResponse calls guardian_epoch a 32-hex identifier.
- P0-E ticket claims now bind owner_epoch as an integer.

Before integration, define two distinct fields everywhere:
- guardian_instance_id: immutable 128-bit identifier for this Guardian process instance;
- owner_generation: positive TPM NV monotonic counter.

Do not overload guardian_epoch for both. Migrate host/lease/response contracts and tests together, with explicit versioning. The ticket must bind both Guardian instance ID and owner_generation.

## Required tests before integration acceptance

- no dispatch before complete mutual handshake and live pipe-bound peer authentication;
- SID-only/raw-token helper cannot create an authenticated context;
- request JSON cannot override Gateway, Guardian, connection, Owner Lease or trusted clock fields;
- Guardian instance ID and owner_generation mismatch reject;
- policy/capability/handler/resource mismatch reject;
- ticket signature, expiry, revocation, key rotation and nonce replay reject;
- ticket consume + dispatch-intent insert atomic under multi-thread/multi-process races;
- duplicate ALREADY_CONSUMED is query-only and never submits;
- COMMIT uncertain never submits;
- crash injection at every PREPARED/CLAIMED/RUNNING/terminal boundary;
- Owner Thread rechecks lease and intent CAS before handler;
- CREATE and COMPLETE idempotency prevents duplicate OS effects;
- resource observer reconciliation required after unknown outcomes;
- SQLite trigger tampering and full DB/WAL rollback fail closed with independent anchor;
- complete offline suite and independent extraction; separate Windows-native acceptance only after real adapters exist.

## Explicit non-goals

This design does not enable SCM registration, Named Pipe creation, token impersonation, real cryptographic provider, TPM key creation, real Worker/Job/Pipe resources, network APIs, Make execution, trading, public deployment or any external write.
