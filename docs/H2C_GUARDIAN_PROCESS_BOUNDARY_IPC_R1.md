# H2-C Independent Guardian Process Boundary and Authenticated IPC r1

Status: ARCHITECTURE DESIGN ONLY. No Guardian service is installed, registered, started, or connected to production.
Date: 2026-12-19
Owner: Chat 11 (mainline engineering); Chat 5 (independent read-only review).

## 1. Decision and threat boundary

Guardian MUST run in a separate Windows process from Gateway, AgentRuntime, plugins and Workers whenever any caller or code in those processes is not fully trusted. The in-process GuardianOwnerThread remains an offline composition primitive only. Python closures, private attributes, slots and write-once guards are not a security boundary against hostile code in the same interpreter.

The independent Guardian process is the only process permitted to hold:
- cross-process owner mutex and its dedicated owner thread;
- TPM NV authorization capability and TPM backend;
- native Worker, Job, Pipe, Event, OVERLAPPED and process/thread handles;
- trusted OS adapter and static handler registry;
- Guardian owner/epoch and recovery state.

Gateway may hold policy and approval state, normalized request data, logical resource IDs, opaque tickets and audit references only. No native handle, pointer, Win32 API object, Guardian adapter, handler callable or close-capable capability crosses IPC.

## 2. Process and identity topology

| Process | Identity | Responsibilities | Forbidden custody |
| --- | --- | --- | --- |
| Guardian Windows Service | Dedicated virtual account NT SERVICE\\XGPlatformGuardian and its service SID | Sole OS owner, TPM/owner fence, Ledger, recovery, IPC server, handlers | Gateway secrets, plugins |
| Gateway Windows Service | Separate virtual account NT SERVICE\\XGPlatformGateway and its service SID | Policy, approvals, request normalization, IPC client | Native handles, TPM authorization, Guardian adapter |
| Worker | Restricted per-worker token/identity where feasible | One static allowlisted handler under Job containment | Guardian/Gateway service SID, keys, arbitrary commands |
| Agent/plugin runtime | Untrusted relative to Guardian | Submit bounded requests through Gateway | Direct Guardian memory, service token, native handles |

Guardian and Gateway must not share an account, service SID, writable binary/config directory or private authorization secret. Guardian image/config is writable only by SYSTEM and Administrators; runtime data and TPM authorization material are accessible only to Guardian identity and SYSTEM. The service SID must be enabled in SCM and verified from the live process token.

Dedicated virtual service account is the baseline; do not default to LocalSystem. If TPM access cannot be performed under the chosen identity, stop and produce a separately reviewed privilege design. Do not silently elevate the whole service.

Existing windows_service_identity.py and windows_named_pipe.py are Gateway/Worker-era components. Their Gateway identity, endpoint namespace and DACL are not Guardian authentication and must not be reused unchanged.

## 3. Guardian lifecycle and owner-thread custody

1. SCM starts the Guardian image under its dedicated service identity.
2. Guardian verifies service SID, image/config ACL, executable identity and supported protocol configuration.
3. Guardian starts its dedicated native owner thread. That same OS thread acquires the cross-process mutex, reconciles TPM NV binding/counter and owns all subsequent mutex operations.
4. Guardian opens and validates the independent durable Ledger.
5. Guardian enters RECOVERY_ONLY and reconciles every non-CLOSED request and OS resource against current OS observations.
6. Only after owner fence, TPM anchor, Ledger, recovery and resource accounting pass may Guardian create its business IPC endpoint and publish READY.
7. Any failed, unknown, timed-out or uncommitted check leaves Guardian RECOVERY_ONLY/FENCED with no accepting endpoint.

The mutex is owned by a kernel thread, not a Python object. It must not be acquired by one thread and released by another. The owner thread remains alive while holding it. Process termination is the crash boundary; the next process treats WAIT_ABANDONED as a recovery event and reconciles durable owner identity before business work.

Shutdown: stop accepting; reject new mutations; drain or quarantine in-flight requests; persist shutdown intent; close each Guardian resource with positive evidence; stop IPC; release TPM/owner fencing in the defined order; then report STOPPED. Timeout means STOPPING/UNKNOWN, not proof of release. SCM recovery actions must never bypass owner mutex, TPM counter, Ledger or recovery gate.

## 4. Guardian-specific Named Pipe endpoint

Use a local-only, versioned Guardian namespace such as \\\\.\\pipe\\XGPlatformGuardian.v1. Requirements:
- PIPE_REJECT_REMOTE_CLIENTS;
- protected DACL: Guardian service SID, explicitly authorized Gateway service SID, and SYSTEM only; no broad Users or Authenticated Users access;
- FILE_FLAG_FIRST_PIPE_INSTANCE; startup fails if another process owns the name;
- length-prefixed bounded framing, strict UTF-8 JSON, exact field sets, duplicate-key rejection and hard frame-size limit;
- connection, outstanding request, queue and per-client rate limits;
- overlapped I/O with bounded deadlines and explicit cancellation/drain semantics.

Guardian must have its own service SID, endpoint namespace and DACL. Existing XGPlatformGateway pipe names and Gateway/Worker ACL are not acceptable substitutes.

## 5. Mutual OS peer authentication

A pipe DACL is an access gate, not complete peer authentication. Both peers authenticate the live process before accepting application messages.

### Gateway authenticates Guardian server
1. Open only the pinned Guardian pipe namespace; never accept arbitrary caller-supplied pipe names.
2. Obtain server PID with GetNamedPipeServerProcessId.
3. Open that process with limited query rights; bind the process handle to PID plus process creation FILETIME; verify it is alive and its token contains the exact Guardian service SID.
4. Verify configured service identity and Guardian image path/signature or deployment-pinned image identity.
5. Reject PID reuse, inaccessible process/token, SID/image/creation-time mismatch, unsupported protocol or any UNKNOWN identity result.

### Guardian authenticates Gateway client
1. Obtain client PID with GetNamedPipeClientProcessId.
2. Impersonate the pipe client and inspect the effective token; require the exact configured Gateway service SID and reject unexpected interactive/elevated identities.
3. Bind PID to process creation FILETIME using a live process handle; verify identity remains stable for the connection.
4. Confirm the peer is the expected Gateway service instance, not merely a process with a supplied JSON SID/PID.
5. Revert impersonation in a guaranteed cleanup path before any Guardian operation.
6. Any impersonation, token, process, SID, PID or creation-time failure rejects and closes the connection.

Identity is derived from the OS-connected pipe and token, never trusted from JSON. PID plus creation time is connection-bound; reconnect requires fresh authentication.

### Session handshake
After OS identity checks, exchange fresh 256-bit challenges, protocol version range, service instance IDs and a fresh session ID. Each side returns a proof bound to endpoint role, both identities (SID/PID/creation FILETIME), both challenges, session ID, protocol version and connection-specific channel identifier. Use a reviewed cryptographic construction, constant-time proof comparison, short deadline and single-use challenges.

OS identity checks and pipe ACL are the primary local machine authentication. Do not create a shared plaintext HMAC secret in both services merely to claim mutual authentication. If message-level MAC/signatures are required, keys belong to a separately reviewed protected key provider, never Gateway plugins or Workers. Key rotation and restart/recovery semantics must be defined first.

## 6. Message contract and authorization

guardian_ipc_contract.py is the offline data-only DTO baseline, not authenticated transport. Preserve strict JSON, duplicate-key rejection, bounded payload, exact schema, canonical payload digest and no-native-handle properties.

Each request binds protocol version, session/request/message IDs, one-time nonce, operation, static handler ID, capability, normalized payload and recomputed digest, policy fingerprint, short-lived one-time authorization ticket, issue/expiry time and idempotency identity.

Guardian independently validates every field. It must not trust approved=true, Gateway role names, client-provided PID/SID, capability strings or caller-provided digest without recomputation.

The ticket must be verifiable by Guardian but not forgeable by Gateway plugins or Workers. Approval issuer/key custody is separate from ordinary Gateway business code. Ticket binding includes authenticated Gateway SID/PID/creation time, session, request, handler, capability, payload digest, policy fingerprint, expiry, nonce and permitted operation. Guardian atomically consumes nonce/ticket in its durable Ledger before irreversible resource creation or handler start. Duplicate request IDs return prior durable state and never start a second execution.

Only allowlisted operations are accepted. QUERY_REQUEST is read-only. CREATE_REQUEST and COMPLETE_REQUEST require Guardian-side state-machine and ticket checks. Unknown fields/enums, unsupported versions, oversized messages, stale sessions, expired tickets, replay, policy mismatch and ambiguous authorization fail closed.

Responses contain data only: request/session/message IDs, Guardian epoch, result enum, durable request state, logical resource IDs, retryability and audit event ID. Never return native handles, pointers, process handle values, close tokens or callable capabilities.

## 7. Framing, concurrency and timeout semantics

Use a fixed-width unsigned length prefix, strict maximum frame size (initial proposal 64 KiB), exact-read semantics. Reject zero/oversize frames, partial frames, malformed UTF-8, duplicate JSON keys, trailing bytes and invalid schema.

Limit each session to bounded outstanding requests; serialize mutations through the Guardian owner thread/command queue. IPC I/O threads may parse DTOs but must never call OS adapters or access native handles.

Timeout/disconnect returns UNKNOWN / QUERY_REQUIRED. It does not cancel a committed operation, prove termination, close a resource or release capacity. Reconnect, reauthenticate and query the same request ID. Never retry a mutation under a new ID merely because the response was lost.

Fault injection must cover backpressure, queue-full, malformed frames, slow clients, disconnect during write, shutdown with in-flight I/O, cancellation races and process exit.

## 8. Failure and recovery

- Owner-fence loss: stop accepting, close listener if possible, enter durable FENCED; never release stale lease.
- TPM binding/read/increment failure or ambiguous result: durable quarantine; no automatic reprovision or fallback.
- Ledger unavailable/corrupt/rolled back/non-writable/commit unknown: no business listener.
- Authentication/protocol failure: reject and audit bounded reason code; do not disclose secrets or resource details.
- Gateway crash/disconnect: preserve durable request state; never infer that Worker work is safe to replay.
- Guardian crash: kernel abandons mutex; next instance enters RECOVERY_ONLY, obtains TPM-anchored epoch, reconciles every non-CLOSED resource and only then reopens endpoint.
- SCM restart must not bypass owner mutex, TPM counter, Ledger or recovery.
- Unknown resource or uncertain Close/Terminate remains UNKNOWN_QUARANTINED; capacity is not released.

## 9. Trust boundary and non-claims

The process boundary protects Guardian custody from ordinary code execution in Gateway/Agent/plugin/Worker processes only if service identities, image ACLs, pipe ACL, OS authentication and executable integrity are correctly configured and verified.

It does not protect against local Administrator/SYSTEM compromise, kernel compromise, malicious Guardian binaries, compromised approval authority or malicious code already executing inside Guardian. Guardian and its deployment chain remain trusted computing base.

Not implemented: Guardian/Gateway service binaries; SCM registration/start; provisioned service SIDs/accounts/ACLs; actual Guardian pipe listener/client and peer authentication; transcript proof; TPM key custody; ticket issuer/verifier; durable nonce consumption; cross-process mutex adapter; production resource adapter; atomic Job creation; installer/upgrade/recovery actions.

## 10. Implementation and acceptance sequence

1. P0-A: offline process-entry contracts and side-effect-free import tests; no SCM registration.
2. P0-B: Guardian-specific service SID, endpoint namespace, DACL model, remote-client rejection and first-instance Fake tests.
3. P0-C: mutual PID/process-creation-time/token-SID/impersonation adapter; test PID reuse, token mismatch, impersonation failure and UNKNOWN.
4. P0-D: transcript-bound handshake, version downgrade rejection, single-use nonce, reconnect invalidation and strict framing.
5. P0-E: separate approval issuer/key custody, ticket binding, durable atomic nonce consumption and idempotency.
6. P0-F: integrate Guardian host, owner thread, TPM coordinator, Ledger and listener behind RECOVERY_ONLY/READY only after A-E review.
7. P0-G: crash/fault matrix and Chat 5 independent read-only review.
8. H2-D: isolated Windows SCM/service SID/Named Pipe/TPM/Win32 validation. Installing or starting services requires separate explicit user approval.

No stage may skip a predecessor. Fake tests close only their named offline scope; they do not establish real Windows/TPM/SCM production acceptance.

## 11. Required invariant checklist

- [ ] Only Guardian can access TPM NV authorization and owner-fence resources.
- [ ] Only Guardian creates, observes, terminates and closes Worker/Job/Pipe/Event/OVERLAPPED resources.
- [ ] Gateway/Worker cannot write Guardian image/config/runtime data.
- [ ] Guardian pipe DACL is Guardian SID + explicit Gateway SID + SYSTEM; remote clients rejected.
- [ ] Both peers authenticate token SID, PID and process creation FILETIME on every connection.
- [ ] Session transcript binds both identities, challenges, session and protocol version.
- [ ] Caller-supplied identity and approval booleans are ignored.
- [ ] Every mutation binds durable request ID, nonce, ticket, policy fingerprint and canonical payload digest.
- [ ] Nonce/ticket consumption is atomic and durable before resource creation.
- [ ] IPC threads cannot call native adapters; mutations serialize through Guardian owner thread.
- [ ] No native handle or close capability appears in DTOs, responses, logs or Ledger.
- [ ] Timeout/disconnect is UNKNOWN; reconnect queries same request ID.
- [ ] READY requires TPM, owner fence, Ledger and full recovery.
- [ ] SCM restart cannot bypass abandoned-mutex reconciliation.
- [ ] SCM install/start and real Windows operations remain separately approved and disabled.

## 12. Existing module mapping

- guardian_ipc_contract.py: pure DTO validation only; not authenticated transport.
- guardian_service_host.py: offline lifecycle composition; later hosted inside independent Guardian, not Gateway.
- guardian_runtime.py: recovery supervisor only; OS adapter remains injected/unimplemented.
- guardian_owner_thread.py: in-process primitive; later runs only inside Guardian and is not exposed to Gateway.
- windows_named_pipe.py and windows_service_identity.py: Gateway/Worker-era primitives; require Guardian-specific identity, namespace and reviewed authentication.
- gateway_service_host.py: historical Gateway-owned prototype; frozen and disconnected.

## 13. P0-B offline Guardian identity and pipe-security contracts

Added pure offline module guardian_security_contract.py. It defines separate pinned Guardian/Gateway service identity specifications, the required unrestricted service-SID configuration value, a Guardian-specific versioned pipe namespace, a protected three-principal DACL model (SYSTEM and Guardian full access; Gateway generic read/write), and strict enabled/non-deny-only service-SID claim validation.

The peer capture contract obtains PID from the connected pipe API, opens one process handle, and performs PID, liveness, creation-FILETIME, token-SID and pinned image-digest checks through that same retained handle. The binding owns and closes that handle. Caller-supplied message PID is not an identity source.

This is not a Win32 implementation. No service SID is resolved/provisioned, no SCM configuration is read or changed, no token is opened, no process handle or pipe is created, and no ACL is applied. Production must implement secure image-file signature/identity validation and service-instance binding; a caller-supplied digest is not production proof.

## 14. P0-A/P0-B offline Guardian service and peer identity contract result

Implementation files:
- src/xg_platform/guardian_security_contract.py
- tests/test_guardian_security_contract.py

The offline contract now covers pinned, distinct Guardian/Gateway service account names and SERVICE_SID_TYPE_UNRESTRICTED configuration; a fixed Guardian-only versioned endpoint name; exact protected DACL model with SYSTEM + Guardian full access and Gateway read/write; exact enabled, non-deny-only service SID validation; explicit rejection of restricted process tokens; pipe-derived peer PID; one retained process handle for PID, liveness, creation FILETIME, token SID and image digest checks; PID reuse/exit, token mismatch, image mismatch, adapter failure and handle cleanup; immutable connection binding.

Focused tests: 16/16 PASS. Full platform suite: 601/601 PASS. Python 3.12 warnings-as-errors compileall: PASS. Import remains side-effect-free.

The implementation is Fake/contract-only. It does not resolve actual service SIDs, inspect real SCM service configuration or process tokens, verify an Authenticode signature, create a pipe/process handle, or apply a DACL. The image digest is still supplied by the injected adapter and is not itself proof of a trusted executable. Actual Win32 adapter, service-instance binding, impersonation/RevertToSelf and service installation remain OPEN and require isolated Windows acceptance.

## 15. P0-C impersonation/revert offline state contract

Added guardian_impersonation_contract.py. The per-IPC-thread guard permits only a short operation that impersonates the connected pipe client, reads token claims, and unconditionally attempts RevertToSelf before returning claims for validation. It does not expose or pass an impersonation token to Guardian owner/worker threads. It binds to the creating thread and rejects cross-thread reuse.

Any RevertToSelf false/exception result permanently poisons the guard and invokes the injected process/thread fence. If the fence cannot be confirmed, it raises a fatal error. Subsequent use is refused even if a later fake RevertToSelf would succeed. This is a Fake state contract only; a production implementation must ensure the IPC thread cannot return to its work loop and that process-wide Guardian FENCED is durable when thread cleanup is uncertain.

No real ImpersonateNamedPipeClient/RevertToSelf call is made.

Impersonation Fake tests: 12/12 PASS. Combined current platform suite after P0-C: 613/613 PASS. Warnings-as-errors compileall: PASS. No real token impersonation or thread termination API was called.

## 16. P1 remediation: impersonation TokenIsRestricted and connection identity binding

P0-C now requires an explicit is_thread_token_restricted() query while the connected pipe client is impersonated. A missing, throwing or non-boolean result fails closed; a restricted impersonation token is rejected only after the finally-equivalent RevertToSelf attempt.

BoundPeerProcess now retains the exact pipe handle value used to obtain the pipe peer PID and capture PID/creation FILETIME/process-token claims. authenticate_bound_gateway_peer() requires the same pipe handle, Gateway-client role, the expected Gateway SID in the process-handle identity and in the impersonated thread token. It returns an immutable data-only AuthenticatedPipePeer binding.

RevertToSelf false/exception now raises a BaseException-derived fatal control-flow error (so ordinary except Exception handlers cannot swallow it) and requires both an explicit Guardian process-fence callback and IPC-thread fence callback to return exactly True. Both are invoked; if either is not confirmed, fatal escalation remains. This remains an injected Fake contract: it does not itself terminate a process or prove durable FENCED. Production must implement process termination or an uncatchable service-fatal path after durable Guardian-wide quarantine; Python cannot make a catchable exception an OS security boundary.

Tests include restricted token rejection, restricted-state query failure, BaseException cleanup, process/thread fence failure, pipe-handle mismatch, role mismatch, process SID vs impersonated token SID mismatch and successful same-connection binding.

## 17. P1 remediation result and trust boundary

The P0-C Fake contract now explicitly queries the impersonated thread token restricted state; query failure/unknown is rejected after RevertToSelf. The process-peer binding carries the exact pipe handle value used to capture the connected PID and process creation FILETIME. Gateway authentication requires the same pipe handle, Gateway role, and matching Gateway service SID from both the retained process-handle token and the impersonated thread token.

RevertToSelf false/exception invokes both independent fence callbacks. Their contract semantics are strict: the process callback may return True only after Guardian-wide durable FENCED is committed; the thread callback may return True only after the IPC thread is permanently removed from its work loop. False, exception, or unknown result escalates as ImpersonationFatalError, which derives from BaseException so ordinary except Exception blocks do not swallow it.

Important non-claim: BaseException is still catchable by code that deliberately catches BaseException, and Python cannot guarantee process termination or durable quarantine by itself. The Fake contract only verifies that both fence callbacks are mandatory and their positive acknowledgements are required. The actual Windows service adapter must commit durable Guardian FENCED and terminate/fail-stop the Guardian process if RevertToSelf cannot be proven. No production guarantee is claimed.

Focused Guardian security + impersonation tests: 35/35 PASS. Full offline platform suite: 620/620 PASS. Python 3.12 warnings-as-errors compileall: PASS. No SCM, service, Named Pipe, process token, ACL, firewall, port, TPM or external API operation was performed.

## 18. P0-D transcript-bound mutual handshake Fake contract

Added guardian_handshake_contract.py and its dedicated tests. Gateway initiates with a fresh 128-bit session ID and 256-bit challenge; Guardian responds with its own fresh 256-bit challenge. Both messages bind the verified service identities (SID, PID, process creation FILETIME, service instance ID), role, supported protocol version lists, selected highest common version, session ID and per-pipe connection binding ID into one canonical transcript.

The state machine requires Gateway client proof, Guardian server proof, and a final Gateway Finished proof before Guardian marks the session ESTABLISHED. Every message/proof is role- and stage-bound; wrong state, identity, connection, session, role, challenge shape, proof or replay result fails closed. Protocol downgrade is rejected unless the selected version is exactly the highest common version and at/above the pinned minimum. Closing invalidates the transcript; reconnect creates a new session and fresh challenges.

Cryptographic proof generation/verification is an injected ReviewedHandshakeCrypto protocol. Guardian also requires an injected DurableHandshakeReplayRegistry whose consume_once operation must be an atomic durable one-time consume. Neither cryptographic algorithm nor durable SQLite implementation is supplied here; tests use Fake adapters only. This avoids inventing a home-grown HMAC/key exchange.

No pipe transport, actual channel-binding API, certificate/signature/key provider, SCM service instance query, durable replay table, network operation or Windows API is implemented. The connection_binding_id must be minted by the trusted accepted-pipe context, not accepted from arbitrary application JSON. P0-D remains Fake contract only pending independent audit and later Win32 acceptance.

Handshake version input validation was tightened: malformed/non-iterable version offers, bool-as-integer components and duplicate versions are rejected rather than silently normalized. The minimum-version tuple rejects boolean components as well.


## 19. P0-C live pipe-binding P1 remediation

The prior process binding accepted a closed BoundPeerProcess because authentication checked only its numeric pipe-handle value. The contract now requires a live connection-generation snapshot from the trusted pipe adapter: is_pipe_connected() and get_pipe_connection_generation() must report the accepted connection. The binding retains that generation together with the process handle and identity.

Before impersonation and again after token capture/RevertToSelf, Gateway authentication verifies that the binding is not closed, the process handle still identifies a live process, the pipe remains connected, and the adapter reports the exact same connection generation. A disconnect/reconnect that reuses the numeric pipe-handle value therefore cannot revive an old binding. Capture also checks the generation before and after process identity acquisition.

This remains an offline adapter contract. The production pipe adapter must derive the generation from its own accepted-connection object/lifecycle, not from message JSON or caller-supplied data; the Fake contract cannot prove Win32 handle-generation semantics or eliminate every OS-level disconnect race. Production acceptance still requires a real adapter and isolated Windows tests.


## 20. P0-C BaseException cleanup semantics hardening

After RevertToSelf is confirmed successful, process-control exceptions such as KeyboardInterrupt, SystemExit and GeneratorExit are now re-raised unchanged. Ordinary adapter/runtime Exception failures remain normalized to ImpersonationError. RevertToSelf is still attempted before either class of exception can escape. This preserves host shutdown/interruption semantics without weakening the mandatory cleanup path.
