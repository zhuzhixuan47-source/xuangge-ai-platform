# H2-C Guardian Ledger Schema Mapping

Status: DESIGN ONLY - no database migration or production key custody implemented.
Authority: H2C_GUARDIAN_GATEWAY_OWNERSHIP_DECISION.md.

## 1. Existing r4 fields and safe reuse

| Current Ledger field | H2-C meaning | Decision |
| --- | --- | --- |
| request_id | Stable logical request identity | Reuse as primary idempotency key |
| handler_id | Static allowlisted Handler identity | Reuse; validate against Guardian-owned registry |
| gateway_pid / gateway_sid | Gateway peer identity | Treat as observed session metadata, not trusted RPC body fields; add process creation time |
| arguments_sha256 | Canonical payload digest | Reuse for the canonical DTO payload digest |
| policy_fingerprint | Approved policy snapshot digest | Reuse and bind into ticket claims |
| protocol_version | Existing single integer version | Replace with explicit major/minor fields or a documented lossless encoding; do not silently truncate |
| recovery_generation | Ledger restart reconciliation generation | Keep distinct from guardian_epoch |
| worker_pid / worker_created_at | Worker process identity | Retain only as observed identity evidence; add stable process creation time representation and observer provenance |
| worker_terminated / pipe_closed / job_closed / worker_handles_closed | Legacy aggregate close flags | Do not treat as complete H2-C resource inventory; migrate to per-resource logical identity/evidence rows |
| guardian_events | State transition history | Extend with typed event kind, owner epoch, logical resource ID, message ID and observer identity |
| guardian_os_evidence | Signed test adapter evidence | Keep test-only trust semantics explicit; production observer evidence requires a separate trust/custody design |

## 2. New durable metadata

### guardian_meta

- schema_version
- guardian_instance_id
- guardian_epoch
- owner_fence_generation
- migration_reconciliation_required
- capacity_limit

The owner fence must be cross-process and must prevent a stale Guardian from continuing to create or close resources after losing ownership. guardian_epoch is not interchangeable with recovery_generation.

### guardian_gateway_peers

- peer_instance_id
- service_sid
- process_id
- process_creation_time
- authenticated_at
- revoked_at
- guardian_epoch

The process creation time is obtained from the OS after peer authentication. PID alone is not a process-instance identity.

### guardian_authorization_tickets

- ticket_id (unique)
- key_id
- issuer / audience
- request_id
- peer_instance_id
- guardian_epoch
- handler_id / capability / allowed_operations
- payload_digest / policy_fingerprint
- issued_at / not_before / expires_at
- nonce_digest (unique in the durable replay domain)
- consumed_at / consumed_message_id

Ticket signature verification and key custody are not implemented by the DTO module. Gateway must not hold a key that lets it self-issue Guardian-trusted tickets.

### guardian_resources

- resource_id (opaque logical ID, unique)
- request_id
- guardian_epoch
- resource_kind (worker_process, worker_thread, job, worker_pipe, event, overlapped_operation)
- parent_resource_id
- lifecycle_stage
- object_identity_digest
- observer_id
- created_at / last_observed_at / closed_at
- evidence_reference

Never store a native handle value, pointer, raw address or reusable close token.

### guardian_events

- event_id
- request_id / message_id
- guardian_epoch
- event_kind
- prior_state / next_state
- resource_id (nullable only for request-level events)
- occurred_at
- reason_code
- payload_digest

Event rows must not contain raw payloads, secrets, handles or unredacted exception text.

## 3. Transaction boundaries

1. PREPARED transaction: validate request idempotency, peer binding, policy digest, ticket signature and nonce freshness; reserve capacity; persist ticket consumption and request intent atomically.
2. Resource intent transaction: persist logical resource ID and intended resource kind before each OS creation call.
3. Resource creation: Guardian OS adapter creates the resource; immediately register the observed object identity and ownership under the same Guardian epoch. Any uncertain result is quarantined.
4. CONTAINED transaction: persist atomic Job containment proof and Worker process-instance identity. No Resume before this transaction commits.
5. AUTHORIZED / STARTED transaction: persist one-time authorization and start intent before Resume or Handler delivery. Repeated message IDs return the prior result and never replay execution.
6. TERMINAL transaction: persist result digest and execution terminal state separately from resource cleanup.
7. Close transaction: each resource requires its own current-epoch observer evidence; CLOSED and capacity release are committed atomically only when all required resources are confirmed closed.

## 4. Migration rules

- Do not alter the r4 schema as part of the DTO-only PR.
- Before a migration, create a verified backup and record schema/user_version and SHA-256.
- Migration must be transactional and idempotent. A crash at every migration boundary must leave the durable recovery gate closed.
- Existing aggregate close flags cannot be promoted into per-resource evidence. Legacy non-CLOSED requests enter UNKNOWN_QUARANTINED and require current-epoch observer reconciliation.
- Existing recovery_generation values remain intact as recovery history; guardian_epoch is a new independent identity.
- No migration may infer closure from missing PID, inaccessible object, failed Open call or stale evidence.
- Migration tests must cover r4 upgrade, rollback, duplicate ticket nonce, multi-process owner contention, stale owner fencing, and restart during every transaction.

## 5. Current implementation boundary

Implemented in H2-C DTO PR:
- Strict request/response data structures, exact field sets, canonical JSON payload digest, bounded payload/message size, bounded nesting, duplicate-key rejection, non-finite number rejection, logical resource IDs only, and exact common protocol-version negotiation.
- DTO parsing does not authenticate a peer, verify ticket signatures, consume durable nonces, open a Pipe, call Win32, or write the Ledger.

Not implemented:
- Ledger schema migration or new tables;
- Guardian service process, cross-process owner fence, IPC listener/client, OS observer, ticket signer/verifier, key custody, real Win32 atomic Job creation or SCM service.
