# H2-B Guardian Persistent Ledger r1 (offline contract)

## Status and scope

Implemented as an isolated SQLite persistence component for deterministic offline testing. It is not wired into `GatewayServiceHost`, does not launch or supervise a Worker, is not a Windows service, and does not provide production recovery of native OS handles. No production database is created or opened by this increment.

## Durable request identity

`GuardianLedger.prepare()` atomically creates a PREPARED row and its initial audit event under `BEGIN IMMEDIATE`. `request_id` is the primary key. Repeating the exact same request identity returns the existing row without creating another event or execution; reusing the ID with a changed handler, Gateway identity, arguments digest, policy fingerprint, or protocol version raises `DuplicateGuardianRequest`.

The ledger stores only the SHA-256 digest of normalized arguments and the policy fingerprint. It does not store raw arguments, approval secrets, tickets, credentials, or handler output. Worker PID and process creation identity may be recorded for later OS reconciliation; native handle values are deliberately not persisted because they are process-local and cannot be trusted after restart.

## State machine

`PREPARED -> CONTAINED -> AUTHORIZED -> STARTED -> COMPLETING -> TERMINATION_CONFIRMED -> RESOURCES_CLOSED -> CLOSED`.

Failure paths may move to `ABORTING` or `UNKNOWN_QUARANTINED`. A restart moves every non-CLOSED row to `UNKNOWN_QUARANTINED` with reason `RESTART_RECONCILIATION_REQUIRED`; it does not infer that a PID exit means handles were closed, does not re-run a handler, and does not release capacity. State transitions use compare-and-swap semantics and are appended to a separate event table in the same SQLite transaction.

Resource closure flags are monotonic confirmations (`worker_terminated`, `pipe_closed`, `job_closed`, `worker_handles_closed`). Capacity is released only after termination and all four resource flags are explicitly confirmed, followed by `RESOURCES_CLOSED` and `CLOSED`. An UNKNOWN row can leave quarantine only after the same complete external reconciliation evidence is recorded.

## Durability and failure policy

SQLite connections use a bounded busy timeout, foreign keys, and `synchronous=FULL`; each mutation is an explicit transaction. Database errors propagate and therefore fail closed. Schema marker is user_version 1. This increment does not yet implement schema migration, backup/restore orchestration, file ACL verification, corruption recovery, Guardian service identity, or a signed inter-process authorization protocol.

## Files and tests

- `src/xg_platform/guardian_ledger.py`
- `tests/test_guardian_ledger.py`
- 11 focused tests cover reopen/idempotency, conflicting replay, compare-and-swap transitions, restart quarantine, capacity retention, full post-restart reconciliation, monotonic resource flags, worker identity immutability/no native handles, concurrent duplicate creation, input validation, and event audit minimization.

## Critical integration blockers

1. Do not connect this ledger to the current `GatewayServiceHost` launch sequence yet. The current host creates a suspended Worker and only then creates/assigns the Job; H-02 design requires closing the Guardian crash window with an atomic Job-at-process-creation contract (or another independently proven containment strategy).
2. The current host creates its in-memory `GuardianRecord` only after Pipe handshake. Before wiring persistence, add durable PREPARED before any native resource creation, then persist each ownership milestone before permitting the next irreversible step.
3. Native handles cannot be restored from SQLite. Guardian restart must re-open/identify OS resources through a separately designed and tested OS reconciliation adapter; if ownership or closure cannot be proven, retain UNKNOWN_QUARANTINED and capacity.
4. No SCM service, service SID, protected DACL, real Win32 API, real Worker, real API, Make execution, or trading is enabled by this increment.

## Acceptance

Offline component tests and full repository tests pass. This is H2-B foundational component progress only; H2-A independent design approval, full H2-B fault injection across every persistence boundary, H2-C isolated Windows SCM prototype, H2-D real service/Win32 acceptance, and H2-E independent audit remain open.
