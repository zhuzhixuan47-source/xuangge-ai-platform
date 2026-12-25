# H2-C Guardian / Gateway Ownership Architecture Decision

Status: AUTHORITATIVE DESIGN / IMPLEMENTATION NOT COMPLETE
Effective date: 2026-12-19
Scope: H-02 and M-01 Guardian, Gateway, Worker, Job, Named Pipe, OVERLAPPED and recovery boundaries.

This is the single authoritative H2-C architecture decision. Older Gateway-owned Worker/Job/Pipe documents are historical prototypes only. This document does not claim that SCM, IPC, real Win32 resources or production services are implemented or accepted.

## 1. Immutable architecture decisions

1. Guardian is the sole creator, owner, observer and closer of all OS-managed resources: Worker process/thread handles, Job Objects, Worker session Pipes, Events, OVERLAPPED operations and their cancellation/drain state.
2. Gateway is the policy and business orchestration boundary, not an OS resource owner. Gateway may hold request_id, logical resource_id, status summaries, audit references and opaque authorization tickets only. It must never receive, cache, serialize, log or close native handles, and must never call a Win32 resource adapter.
3. Worker is not a resource owner. It accepts only constrained static Handler requests after Guardian has completed durable intent, Job containment, identity and authorization checks.
4. Only the Guardian OS adapter may operate native handles. Guardian IPC server, Ledger and Supervisor refer to resources through logical IDs. Ledger stores identity digests and lifecycle evidence, never reusable handle values.
5. No dual ownership and no native-handle transfer from Guardian to Gateway are allowed. During migration, the old Gateway Host is a frozen offline historical prototype and must not run in parallel as a second owner.
6. Guardian must acquire a cross-process exclusive owner fence and a distinct guardian_epoch. An in-process lock is not sufficient. If owner fencing fails, Ledger is unavailable or recovery is incomplete, the business IPC listener must not accept requests.

## 2. Component responsibility matrix

| Component | Sole responsibility | Forbidden |
| --- | --- | --- |
| Gateway Service / Commander | Policy, approvals, normalized payloads, request digests, Guardian IPC calls and logical status | Creating, owning or closing Worker/Job/Pipe/Event/OVERLAPPED; receiving handles |
| Gateway IPC Client | Mutual authentication, protocol negotiation, session binding, bounded DTO encoding and timeout classification | Win32 resource management; treating timeout as closure proof |
| Guardian Service Host | SCM lifecycle, exclusive owner fence, Ledger open, RECOVERY_ONLY/READY/STOPPING gates and listener lifecycle | Accepting business work before recovery; wrapping GatewayHost as Guardian |
| Guardian IPC Server | Authenticate Gateway identity/session/ticket, call Guardian internal APIs, return data-only responses | Returning native handles or trusting caller-supplied approved=true |
| Guardian Supervisor | Recovery coordination and READY gate after full reconciliation | Creating/closing resources or bypassing Ledger evidence |
| Guardian Ledger | Durable request idempotency, Guardian epoch, ticket consumption, logical resource identity digests, events and recovery state | Persisting native handle values or inferring closure from PID absence |
| Guardian OS Adapter | Sole module for Worker/Job/Pipe/Event/OVERLAPPED creation, observation, termination, drain and close | Being called by Gateway; creating resources before durable intent |
| Worker | Constrained Handler execution and protocol response | Arbitrary commands, secrets, resource management or self-granted authority |

## 3. Allowed Gateway API data plane

Gateway-to-Guardian messages contain only bounded, validated data: protocol_version, session_id, request_id, message_id, nonce, issue/expiry times, handler_id, capability, normalized payload and digest, policy_fingerprint, and a one-time authorization ticket. The authenticated peer identity (service SID, PID and process creation time) is obtained from the OS-bound session; it is not trusted merely because the caller included it in JSON.

Guardian-to-Gateway responses contain protocol/session/request/message IDs, guardian_epoch, result enum, request state, logical resource IDs, retryable flag and audit event ID. They never contain native handles, handle addresses, close-capable tokens, Win32 API objects or fields that can be deserialized as handles.

Timeout, disconnect, Gateway exit or cancellation means result unknown / query later. It does not prove Worker termination, resource closure or capacity release. A reconnect queries the same request_id and must not recreate the logical request.

## 4. Mandatory Job containment contract (P0)

The old sequence "ordinary CreateProcessW(CREATE_SUSPENDED), then AssignProcessToJobObject" is forbidden as the new Guardian safety boundary. Guardian can crash between those calls and leave a suspended process outside the Job.

Preferred contract:

1. Guardian creates and configures a JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE Job first.
2. Guardian uses STARTUPINFOEX / PROC_THREAD_ATTRIBUTE_JOB_LIST to include the Job in the atomic CreateProcessW creation attributes, while creating the Worker suspended.
3. The OS adapter reports CONTAINED only after creation succeeds, Job containment is independently verified, and process-instance identity is registered.
4. Attribute setup failure, unsupported OS version, nested-Job incompatibility, membership verification failure or uncertain API semantics fail closed: no Resume, no Handler request, and all unconfirmed resources remain retained/quarantined.
5. There is no silent fallback to create-then-assign. If atomic Job creation is unavailable, Worker startup stays disabled until an independently reviewed alternative proves the crash window is closed.

Required fault injection covers Job creation/configuration, attribute-list setup, CreateProcess success before in-memory or Ledger registration, membership verification and Resume. It must prove there is no uncontained Worker, duplicate Handler execution or premature capacity release.

Current windows_suspended_process.py uses STARTUPINFOEX for an explicit standard-handle list only. It does not implement PROC_THREAD_ATTRIBUTE_JOB_LIST. Therefore atomic Job creation is not implemented.

## 5. Ledger mapping and evidence boundary

The existing GuardianLedger r4 recovery_generation is a ledger recovery generation. It is not automatically the Guardian service-instance guardian_epoch. The implementation must separately define and bind:

- Guardian owner instance ID, guardian_epoch and owner fencing token;
- Gateway process creation time bound to authenticated SID/PID identity;
- ticket_id, key_id, nonce, validity window, allowed operations, consumption state and durable anti-replay scope;
- logical IDs and object-identity digests for Worker, Job, Pipe, Event and OVERLAPPED resources;
- independent events for PREPARED intent, OS creation, identity registration, containment verification, authorized Resume, execution terminal state, termination confirmation, per-resource closure and CLOSED.

Native handle values must never be written to the Ledger. PID absence, Open failure, a single failed handle query, or a test HMAC adapter signing the string CLOSED is not proof that an OS resource is closed. A trusted observer must define a reviewable identity binding and observation algorithm for each resource type. Uncertainty remains UNKNOWN_QUARANTINED.

Ledger r4 and Supervisor PR-01 offline subscopes remain intact; this decision does not claim they have been extended. Any schema migration requires a separate design, backup, tests and independent review.

## 6. Service startup and IPC acceptance gate

Guardian startup order is fixed:

1. Acquire the cross-process exclusive owner fence.
2. Establish the current Guardian instance ID and epoch.
3. Open and validate Ledger schema, integrity and writability.
4. Enter RECOVERY_ONLY, advance recovery generation and reconcile every non-CLOSED request.
5. Obtain trusted current-epoch observations for every logical OS resource.
6. Commit READY only when recovery transactions succeed, no unresolved quarantine remains and capacity accounting is consistent.
7. Only then allow the IPC listener to accept create/Resume business requests.

On stop, Supervisor failure, Ledger failure, owner-fence loss or uncertain resource observation, stop accepting new business requests and enter STOPPING or RECOVERY_ONLY. Never release unconfirmed resources or replay a Handler automatically.

## 7. Migration plan and ownership

Mainline owner: Chat 11. Chat 5 performs independent read-only review only and does not modify files.

- H2-C-01 (current): freeze the sole-owner decision; mark old Gateway-owned designs SUPERSEDED / HISTORICAL PROTOTYPE; publish this authority and a migration map.
- H2-C-02: define pure-data IPC DTOs, protocol version/size limits, result enums and Ledger mapping. No OS handles cross the boundary.
- H2-C-03: compose Guardian service host, IPC server, Supervisor, Ledger and OS adapter. Keep old GatewayServiceHost as a historical Fake prototype, not a production path.
- H2-C-04: implement Guardian-owned atomic Job creation abstraction and Fake fault tests. Real Win32 work waits for a qualified isolated environment.
- H2-C-05: implement mutual identity, process creation time, session binding, ticket validation, nonce replay protection and cross-process owner fencing.
- H2-C-06: complete Fake Guardian/Gateway fault matrix and Chat 5 independent review.
- H2-D: isolated Windows SCM/Win32 validation. Installing, registering or starting services requires separate explicit user approval.

## 8. Superseded documents

These documents remain as historical implementation records and are not current architecture authority:

- TOOL_GATEWAY_SERVICE_BOUNDARY.md - SUPERSEDED; its Gateway-owned Worker/Job/Pipe design is historical only.
- TOOL_GATEWAY_SERVICE_HOST_DESIGN.md - SUPERSEDED; its Gateway-owned Host responsibility boundary is no longer active.
- TOOL_GATEWAY_HOST_OWNED_PIPE.md - SUPERSEDED wherever it conflicts with Guardian sole ownership.

H02_SCM_GUARDIAN_DESIGN_DRAFT.md remains the companion Guardian service-security design. If it conflicts with this H2-C ownership decision, this document prevails.

## 9. Explicitly out of scope

No SCM install/register/start; no real Worker/Job/Pipe/Event/OVERLAPPED creation; no Windows feature, BCD, ACL, firewall, port or network changes; no secret access; no real model API; no Make execution; no trading, payment or deployment.

## 10. Implementation checkpoint - 2026-12-19

H2-C-01 is complete as a design/documentation change. H2-C-02 has a first offline DTO-only implementation in src/xg_platform/guardian_ipc_contract.py with focused tests in tests/test_guardian_ipc_contract.py. The DTO rejects duplicate JSON keys, unknown fields, oversized messages/payloads, excessive nesting, non-finite numbers and native-resource field names; payload digests bind canonical JSON. Responses expose logical resource IDs only.

The companion H2C_LEDGER_SCHEMA_MAPPING.md documents the proposed durable schema and transaction boundaries. It is a design mapping only; GuardianLedger r4 has not been migrated or modified by this checkpoint.

This checkpoint does not implement Guardian/Gateway transport, service processes, OS identity observation, process creation-time binding, ticket signing/verification, durable nonce consumption, cross-process owner fencing, atomic Job creation or real SCM/Win32 operations.

## 11. Process boundary refinement - 2026-12-19

Chat 5 independent review of the Guardian Owner Thread / Command Queue r1 p1p2fix2 checkpoint passed its specified offline/Fake scope but demonstrated that Python function-closure introspection can recover and invoke captured handlers from the same interpreter. Therefore the in-process owner-thread facade is not an isolation boundary against untrusted same-process code.

The production threat model requires a separate Guardian Windows process with a dedicated service identity and Guardian-owned authenticated local IPC. The detailed design-only refinement is H2C_GUARDIAN_PROCESS_BOUNDARY_IPC_R1.md. It does not claim that SCM, service SIDs, Guardian Named Pipe authentication, ticket/key custody, or production resource ownership have been implemented. Existing H2-C-02 DTOs remain data-only contract code; existing Gateway-era Named Pipe and service-identity adapters are not accepted as Guardian authentication without separate implementation and review.

