# H2-C Guardian Connection Lifecycle Mapping

Status: DESIGN / INTERFACE AUDIT ONLY  
Owner: Mainline engineering (总经理)  
Scope: P0-E production identity binding boundary  
Safety: No listener started; no service, ACL, firewall, worker, or runtime state changed.

## 1. Decision

Do not wire `GuardianOfflineConnectionOrchestrator` directly into `GuardianServiceHost` or any production listener.

The current orchestrator is an offline composition adapter. Its public entrypoint accepts an already-created integer pipe handle and an externally supplied connection binding ID; it uses injected peer, impersonation, crypto, and replay APIs; it mints session contexts through `open_offline_connection` / `establish_offline_session`. These are explicit test seams, not a production accept path.

The repository does not currently expose one canonical Guardian-owned acceptor that owns the complete chain:
CreateNamedPipe -> connect completion -> peer identity capture -> impersonation/revert on the owning IPC thread -> bounded PipeChannel -> transcript handshake -> durable replay consume -> session capability publication -> disconnect/drain/close.

Creating a second listener or adapting the existing Gateway/Worker channel as if it were Guardian-owned would violate the established ownership decision. Therefore production identity binding remains OPEN / NOT TESTED.

## 2. Existing component map

| Existing component | What it provides | Boundary / missing integration |
|---|---|---|
| `guardian_security_contract.capture_pipe_peer` | Pipe handle + connection generation bound PID, process creation FILETIME, service SID, restricted-token state, image digest; returns `BoundPeerProcess` | API is injectable; production Guardian acceptor does not currently own and supply its live accepted handle |
| `guardian_impersonation_contract.PipeClientImpersonationGuard` | Same-thread impersonation, token SID claim capture, mandatory RevertToSelf, thread/process fencing on revert failure | Guard binds to construction thread; must be constructed and used inside the dedicated IPC connection thread, not a generic service startup thread |
| `guardian_handshake_contract.GuardianGatewayHandshake` | Transcript-bound mutual proof, protocol negotiation, replay registry call, ESTABLISHED state | Identity and crypto/replay implementations are injected; no production-reviewed key custody or durable replay implementation is wired |
| `guardian_authenticated_session.GuardianSessionAuthority` | Guardian-sealed peer/session contexts; dispatch authorization and close serialization | Current session mint methods are explicitly offline-only |
| `guardian_connection_orchestrator.GuardianOfflineConnectionOrchestrator` | Offline sequencing of peer capture, impersonation, handshake and offline session minting | Not a listener, does not own PipeHandleOwner/PipeChannel, no SCM lifecycle, fake providers in tests |
| `windows_pipe_server_factory.PipeServerFactory` | Native Win32 CreateNamedPipe factory and live DACL/owner verification | Generic pipe factory; no Guardian-specific accepted-connection/session lifecycle composition proven |
| `windows_pipe_connection.Win32PipeConnection` | Bounded ConnectNamedPipe / cancellation lifecycle | Module describes Gateway server-side lifecycle; not a complete Guardian acceptor |
| `windows_pipe_handle_owner.PipeHandleOwner` | Single owner for pipe handle, active I/O drain, disconnect and close | Must be the one resource owner; orchestrator must not close raw pipe handle itself |
| `windows_named_pipe.PipeChannel` + `windows_pipe_transport.Win32OverlappedTransport` | Framed bounded strict-JSON channel and cancellable OVERLAPPED I/O | Transport API alone does not establish Guardian peer identity or session trust |
| `guardian_service_host.GuardianServiceHost` | Owner-fence -> recovery -> READY -> listener start ordering | Host accepts an injected listener contract; it does not itself prove the listener uses Guardian authenticated connections |
| `guardian_composition_root.GuardianCompositionRoot` | Offline dispatch composition with FakeRecoveryFenceProofProvider | Explicitly offline-only; cannot be used as production SCM/TPM composition |

## 3. Required production ownership chain

A future production implementation must be a single Guardian-owned connection component, created only after the Guardian service has acquired its durable owner lease and recovery gates:

1. **Accept** — Guardian listener creates the pipe with the Guardian service SID DACL and remote-client rejection. It transfers the raw handle exactly once into `PipeHandleOwner`; no other object closes it.
2. **Connect** — bounded connect completion is attached to that owner. The accepted connection receives a Guardian-generated, non-client-controlled 128-bit connection binding and kernel connection generation.
3. **Capture** — on the dedicated connection thread, capture peer PID, process creation FILETIME, service SID, token restriction state and pinned image identity from the accepted pipe. Keep the process handle owned until connection teardown.
4. **Impersonate/revert** — construct `PipeClientImpersonationGuard` on that same dedicated connection thread. Perform short-lived impersonation, validate the thread token, always RevertToSelf, then revalidate pipe generation and peer liveness. Revert failure fences both thread and Guardian process and must not resume the connection.
5. **Channel** — bind `PipeChannel` to an `OwnedPipeTransport` that uses the same `PipeHandleOwner`; enforce frame/message bounds, deadlines, cancellation and strict DTO parsing.
6. **Handshake** — derive Gateway PID/SID/process creation identity exclusively from the captured peer; validate hello identity against it. Use reviewed production cryptography and a durable cross-process replay registry. No session is published until both Finished proofs and replay consumption succeed.
7. **Session mint** — replace offline mint methods with a production-only mint capability held by the Guardian connection owner. It must bind Guardian instance, owner generation, peer identity, connection binding, handshake transcript/session ID and live connection owner. Gateway DTOs never carry authority fields.
8. **Dispatch** — expose only `EstablishedSessionContext` to the existing Dispatcher/Composition facade. Preserve the existing authority lock through Ledger intent preparation and OwnerThread queue admission.
9. **Teardown** — on disconnect, peer exit, generation mismatch, handshake failure, timeout, owner-fence loss or shutdown: stop reads, revoke session, cancel and drain channel I/O, release peer process handle, then let `PipeHandleOwner` disconnect/close. Unknown native completion or failed close is quarantined, never silently released.

## 4. Thread and lock order

- The impersonation guard is thread-affine. Connection accept, impersonation, handshake processing and teardown that touches the guard must be serialized on the same dedicated connection thread.
- Never hold the session authority lock while waiting for blocking pipe I/O, process termination, or native handle drain.
- For dispatch: acquire session authority admission lock -> validate current owner/session/connection -> Ledger durable intent work -> OwnerThread queue admission -> release authority lock. Close first prevents new admission, then waits for admitted dispatch windows, revokes session, and only then tears down transport resources.
- PipeHandleOwner's internal I/O lease/drain lock remains below the connection lifecycle; do not call back into dispatch while holding its condition lock.
- If a fence is lost, no retry may re-open admission under the old Guardian instance or owner generation.

## 5. Production acceptance gates (all required)

- [ ] Exact Guardian service identity and installed service SID are verified from the running SCM service process.
- [ ] Guardian-owned listener and accepted connection are proven to use the same PipeHandleOwner for every native pipe handle.
- [ ] Real Win32 peer capture binds PID, creation time, service SID, token restrictions and image identity to the live pipe generation.
- [ ] Real same-thread impersonation/revert tests include failure injection for every API boundary; RevertToSelf failure confirms process and thread fencing.
- [ ] Production-reviewed cryptographic provider has key custody, algorithm/version policy, transcript binding, constant-time proof verification and key rotation design.
- [ ] Durable replay registry survives Guardian restart and concurrent process races; replay rejection precedes session mint.
- [ ] Session mint is unavailable to offline/fake composition and impossible through DTO or public caller-supplied identity fields.
- [ ] Disconnect/close/owner-fence-loss races prove no dispatch admission after revocation and no handle close while I/O is outstanding.
- [ ] SCM start/stop, service restart, crash recovery, stale owner generation, and real Windows integration tests pass.
- [ ] Independent Chat5 read-only audit returns PASS for the frozen production candidate.

## 6. Current result and next implementation step

Current result: OFFLINE ORCHESTRATION TESTS PASS; PRODUCTION GUARDIAN PIPE IDENTITY BINDING OPEN / NOT TESTED.

Next implementation step is not to start a listener. First introduce a narrow Guardian-owned accepted-connection owner interface around the existing `PipeHandleOwner`, connect completion and `PipeChannel`, then test its ownership transfer and close/drain contract with injected APIs. Only after that contract passes should the OS peer capture and thread-affine impersonation be attached to its dedicated connection thread. Keep offline session minting explicitly separate until production crypto and durable replay gates have independent evidence.


## 7. 2026-12-23 implementation increment: single-owner connection leases

Implemented in this increment:

- PipeHandleOwner.close() now serializes all native teardown through a per-owner close lock. Concurrent close callers cannot race DisconnectNamedPipe or CloseHandle; confirmed CLOSED remains idempotent.
- Every I/O lease is an exactly-once release token, including concurrent/double release and exception cleanup.
- Once close starts, new I/O leases are rejected; the owner cancellation event is raised; native disconnect/close waits until all active leases drain.
- Disconnect or CloseHandle uncertainty moves the owner to permanent QUARANTINED state. No second native close is attempted against an uncertain handle.
- Added OwnedPipeConnection: a connect-only facade that verifies the wrapped connection uses the same native handle, acquires an owner lease for the complete ConnectNamedPipe/cancel/drain lifecycle, combines caller cancellation with owner shutdown cancellation, and intentionally exposes no disconnect/close API. The raw PipeHandleOwner remains the only pipe disconnect/close authority.
- Existing OwnedPipeTransport remains the required lease boundary for read/write operations and uses the same owner cancellation fence.

New tests: 11 owner/connection contract tests covering close during active lease, timeout then retry after drain, double release, exception cleanup, mismatched handles, disconnect/close failure quarantine, concurrent close, idempotent close, connect cancellation/drain and handle mismatch.

Validation:
- Focused owner/factory/connection/transport tests: 58/58 PASS.
- Full project regression: 964/964 PASS (43.669 seconds).
- py -3 -m compileall -q src tests: PASS.
- No listener, SCM service, production Guardian IPC, real API, or live peer identity capture was started.

Remaining boundary:
- This is a tested offline ownership/lease contract, not yet a production acceptor composition. The caller must keep the raw Win32PipeConnection private and construct/use PipeClientImpersonationGuard on the same dedicated connection thread. A future Guardian accepted-connection component must compose PipeHandleOwner, OwnedPipeConnection, OwnedPipeTransport, peer capture and handshake without exposing raw teardown methods.
- Production Guardian Pipe identity binding remains OPEN / NOT TESTED. Independent Chat5 audit has not been performed for this increment.


Validation addendum (2026-12-23): Added three more OwnedPipeTransport contract tests for close-during-read cancellation/drain, mismatched-handle rejection, and exception lease release. Owner suite is now 14/14 PASS. Final full project regression is 967/967 PASS (43.601 seconds), and compileall remains PASS. This supersedes the earlier interim 964/964 count in this section.


## 8. 2026-12-23 implementation increment: Guardian offline accepted-connection composition

Added `src/xg_platform/guardian_accepted_connection.py` and `tests/test_guardian_accepted_connection.py`.

The new offline-only composition binds one `PipeHandleOwner`, `OwnedPipeConnection`, `OwnedPipeTransport`, and a same-thread Guardian orchestrator factory into one accepted-connection lifecycle:
- ConnectNamedPipe is completed through the owner-leased connect facade before peer identity capture begins.
- The orchestrator factory is invoked only after connection completion and on the same dedicated IPC thread, so `PipeClientImpersonationGuard` is constructed on the thread that will perform impersonation/revert.
- Connection binding IDs are generated by the Guardian component (`secrets.token_hex(16)`), not accepted from a client DTO.
- Transport is unavailable until peer authentication has completed; cross-thread lifecycle and transport use are rejected.
- Connect, guard construction, or peer authentication failure closes the offline peer lifecycle when present and closes the single native handle through PipeHandleOwner only.
- `GuardianOfflineConnection` now records its creating thread and rejects handshake/peer-liveness operations from another thread.

New accepted-connection tests: 6/6 PASS. Guardian connection orchestrator tests: 5/5 PASS. Pipe owner/factory/connection/transport focused suite: included in 72/72 focused PASS.

Full validation: 974/974 PASS (43.608 seconds); `py -3 -m compileall -q src tests`: PASS. The initial full-suite run had one transient multiprocessing ledger capacity race; the isolated test passed, and the complete rerun passed without failures.

Boundary: this remains an offline composition contract. It does not create a listener, does not wire SCM, does not provide production Win32 peer capture or a production crypto provider, and does not send/receive the handshake wire protocol. Production Guardian IPC remains OPEN / NOT TESTED. Chat5 independent read-only audit is still required before advancing the gate.


Validation addendum: Accepted-connection shutdown now has explicit CLOSING/FAILED states and serialized close attempts. A timed-out active-I/O drain retains the owner and can be retried after leases drain; the wrapper no longer reports CLOSED before native close is confirmed. Accept-path cleanup preserves the original failure and adds cleanup failure context instead of masking it. Added a close-timeout/retry test. Updated focused accepted-connection suite: 7/7 PASS; final full project regression: 975/975 PASS (43.618 seconds); compileall PASS. This supersedes the earlier 974/974 result for this increment.


## 9. 2026-12-23 increment: owner-bound OVERLAPPED retention ledger

Read-only integration review found that `Win32PipeConnection` creates/retains a `PipeResourceBundle` whose active and unresolved OVERLAPPED operations were not visible to `PipeHandleOwner`. The outer connect lease can end after a cancellation timeout while the bundle still retains a kernel-referenced operation; closing from the owner using only its own lease count would therefore be insufficient.

Implemented:
- `Win32PipeConnection.resource_bundle` exposes its exact operation-retention ledger to the ownership facade.
- `OwnedPipeConnection` binds that ledger to the same `PipeHandleOwner` when the underlying connection provides it.
- `PipeHandleOwner.bind_resource_bundle()` verifies handle identity and lifecycle contract, transfers the bundle acquisition token to `pipe-handle-owner`, and retains the bundle strongly.
- Owner close now fences new bundle operations with `request_close()` and waits for both owner I/O leases and bundle active/unresolved operation records to drain before DisconnectNamedPipe/CloseHandle.
- After confirmed native close, the bundle is marked closed and its transferred acquisition is released. If acquisition transfer is uncertain or the bundle's quiescence state cannot be read, the owner is quarantined and no native close is attempted.
- Drain timeout remains retryable: owner and bundle stay retained; after the quarantine maintenance path confirms operation completion and event cleanup, close can be retried.

Added owner tests for unresolved bundle retention, automatic connection-to-owner binding, transfer interruption after commit, and unknown quiescence state. These tests assert that no native disconnect/close occurs while the bundle is unresolved or ownership state is uncertain.

Validation:
- Pipe owner focused tests: 18/18 PASS.
- Pipe/Guardian focused suite before the final two edge-case tests: 69/69 PASS.
- Final full project regression after all changes: 979/979 PASS (45.898 seconds, exit code 0).
- `py -3 -m compileall -q src tests`: PASS (same command chain exit code 0).
- No production Listener, SCM service, real Win32 pipe session, or production handshake was started. Tests use controlled fake APIs for native boundary behavior.

Remaining boundary:
- This closes the offline owner/OVERLAPPED-ledger integration gap; it does not yet create a production Guardian listener or wire this composition into `GuardianServiceHost` / `GuardianCompositionRoot`.
- Production Guardian Pipe identity binding remains OPEN / NOT TESTED. Production crypto and durable replay providers, real service SID/runtime identity, SCM lifecycle, real peer/token capture, and Chat5 independent audit remain outstanding.
