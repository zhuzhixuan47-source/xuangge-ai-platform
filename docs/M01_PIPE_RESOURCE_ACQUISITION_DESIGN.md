# M-01 Pipe / Connection Resource Acquisition Design (r1)

Status: design baseline only; implementation and real Win32 validation are NOT TESTED.
Owner: mainline engineering. Independent review: read-only audit lane.
Scope: server Named Pipe handle, ConnectNamedPipe connection operation, per-I/O OVERLAPPED operation, Event handle, backing buffer, and Adapter/Guardian ownership handoff.

## 1. Problem statement

The current Pipe lifecycle is split across `windows_pipe_connection.py` and `windows_pipe_transport.py`. Each module keeps its own process-global retained tuple list for unresolved kernel I/O. Those lists preserve Python references locally, but they are not one authoritative ownership ledger, are not transferred to the Gateway Host Adapter, and disappear when their owning process exits. The Pipe handle, Event, OVERLAPPED structure, and I/O buffer can therefore have different implicit owners. A successful Job acquisition token does not close this Pipe/connection gap.

## 2. Required invariants

1. Every acquired native handle or kernel-referenced memory object has exactly one explicit logical owner at a time.
2. A resource bundle is strongly referenced from the first successful native acquisition until confirmed release. No `finally` block may discard the last reference while kernel ownership is uncertain.
3. `CancelIoEx` is a cancellation request, not completion evidence. An OVERLAPPED structure, its Event, its buffer, and the Pipe handle remain retained until a nonblocking completion query establishes a terminal state.
4. `ERROR_NOT_FOUND` from cancellation is a completion race, not proof of completion. Query the operation; if still pending or query fails ambiguously, quarantine the complete bundle.
5. A Pipe handle cannot be closed while a connect/read/write operation is pending, while any operation lease references it, or while any unresolved operation bundle references it.
6. `CloseHandle` failure does not release ownership. Retain the same token and resource references for a bounded maintenance retry; do not manufacture a new token.
7. A failed/ambiguous ownership transfer quarantines both the resource bundle and the token. Never close a possibly aliased numeric handle or release a token whose resource identity/owner cannot be proven.
8. Repeated release, wrong-owner transfer, duplicate ownership registration, and resource/token identity mismatch fail closed.
9. The Adapter may release a token only after all native close/completion operations required by that bundle are explicitly confirmed.
10. Process-local quarantine is not crash recovery. M-01 cannot pass until a separately supervised Guardian owns the native handles and maintains a durable logical-resource ledger.

## 3. Resource model

### 3.1 Pipe resource bundle

A stable `PipeResourceBundle` represents one server/client Pipe lifecycle and holds:

- Pipe handle identity and the API object responsible for its close operation;
- connection state and active operation lease identifiers;
- zero or more operation bundles still referenced by the kernel;
- immutable logical resource ID and generation (not a raw handle as a durable identity).

The bundle itself is the `ResourceAcquisition.resource`. Its child references must remain strongly reachable while the bundle is owned or quarantined.

### 3.2 OVERLAPPED operation bundle

Each connect/read/write attempt receives a distinct `OverlappedOperationBundle` containing:

- parent Pipe bundle reference;
- Event handle, OVERLAPPED Python structure, and I/O buffer;
- operation kind and monotonic operation ID;
- state: `created`, `submitted`, `completion_observed`, `cancel_requested`, `drained`, `quarantined`, or `released`;
- last known Win32 error code (numeric only; never raw exception text in audit logs).

A single operation token owns this complete bundle. The kernel may reference the OVERLAPPED structure, Event, buffer, and Pipe while the operation is pending; they must not be independently released.

## 4. Ownership lifecycle

- `pipe_factory` creates the Pipe handle and immediately creates a token whose resource is the stable Pipe bundle.
- `connection_factory` receives the same token and transfers `pipe_factory -> connection` only after validating bundle identity and unreleased state.
- `adapter` receives the same token and transfers `connection -> adapter` before registering the Pipe in its managed-resource table.
- Each I/O submission creates a separate operation token owned by `transport`; before submission, all Python-side structures and buffer are attached to the stable operation bundle.
- Once submitted, the operation token remains with the transport until completion is confirmed. If cancellation/drain or event close is ambiguous, the complete operation bundle is transferred to Adapter quarantine (or raised as a structured partial-acquisition error carrying the exact token and bundle).
- Adapter may retry only the operation's safe completion/cleanup protocol. It must not reissue the business operation or resend a partially transmitted frame.
- After every operation is terminal and all operation leases are removed, Adapter may disconnect the Pipe, close the Pipe handle, confirm close, then release the Pipe token.

Ownership transfers are single-step and compare-and-swap under the token lock. The old owner must not retain cleanup authority after successful transfer.

## 5. Failure and quarantine rules

| Failure point | Required retained references | Forbidden action |
| --- | --- | --- |
| CreateEvent succeeds, OVERLAPPED allocation fails | Event + operation bundle/token | Do not silently drop Event |
| I/O submission returns pending | Pipe + Event + OVERLAPPED + buffer + operation token | Do not close Event or free buffer |
| CancelIoEx fails except `ERROR_NOT_FOUND` | Entire operation bundle | Do not infer cancellation or close any member |
| Cancel returns `ERROR_NOT_FOUND`, query still pending | Entire operation bundle | Do not treat not-found as drained |
| Completion query fails ambiguously | Entire operation bundle | Do not release token or close Pipe |
| Event `CloseHandle` fails | Operation bundle/token retained for retry | Do not release token |
| Pipe `CloseHandle` fails | Pipe bundle/token retained for retry | Do not remove Adapter registration |
| Token mismatch / already released / transfer throws | Both returned resource and token strongly retained | Do not close alias handles or call release |
| Duplicate Pipe handle or operation ID | New candidate quarantined; existing owner untouched | Do not close duplicate numeric handle |

A terminal completion query is the only evidence that the kernel no longer owns the OVERLAPPED operation. A successful cancellation API return alone is insufficient.

## 6. API contract changes required before implementation

1. Replace raw tuple entries in `_RETAINED_PENDING_CONNECTS` and `_RETAINED_PENDING_IO` with typed operation bundles and one explicit quarantine/ownership interface.
2. Introduce structured acquisition exceptions carrying the exact token and stable bundle for failures after native acquisition.
3. Make creation stages exception-safe: if `CreateEvent` succeeds but OVERLAPPED creation fails, preserve/close the Event through a confirmed owner path.
4. Never call potentially unbounded `GetOverlappedResult(wait=True)` in a bounded cancellation path. Use short bounded waits plus nonblocking completion queries; if the API cannot prove completion by deadline, quarantine.
5. Track active operation leases on the parent Pipe bundle. Pipe close must reject while any lease is active or quarantined.
6. Make close retry idempotent and owner-checked. A failed close preserves the same token and registration.
7. Ensure one authoritative Adapter registry owns Pipe bundles and unresolved operation bundles; transport-local collections may be temporary references only, not the source of truth.

## 7. Guardian boundary

The durable ledger must store logical resource IDs, generation, owner, resource kind, parent-child relationships, state, operation ID, timestamps, and last numeric error. It must not treat raw Windows handle integers as valid after process restart. A separate Guardian process/service must be the actual long-lived holder of native handles and the authoritative close/cancel executor. On Gateway Host failure, the Guardian uses its live handle table plus durable intent records to reconcile operations; after Guardian process death, Windows process teardown closes its handles and the next Guardian instance must reconcile by logical generation rather than replaying stale numeric handles.

No service, Guardian, persistent ledger, real Pipe, or real Win32 resource is created by this design document.

## 8. Required offline tests before real Win32 work

- Event acquired then OVERLAPPED allocation raises: Event remains owned or is confirmed closed.
- Each ownership transfer: valid transfer, wrong owner, released token, mismatched bundle, transfer exception.
- Pending operation cancellation success followed by terminal drain; `ERROR_NOT_FOUND` followed by terminal completion; `ERROR_NOT_FOUND` while still pending; cancellation failure; completion query failure; drain deadline.
- Event close false/exception and retry; Pipe close false/exception and retry.
- Pipe close rejected while an operation lease is pending or quarantined.
- Duplicate Pipe handle / duplicate operation registration does not close the existing owner.
- Partial frame write failure is not replayed; retry is cleanup-only.
- Adapter registry remains authoritative after transport returns/raises; no module-global tuple is the sole owner.
- Restart semantics explicitly prove process-local tokens are not claimed to survive process death.

## 9. Acceptance boundary

A passing offline suite can establish Python ownership/state-machine behavior only. Real Win32 acceptance separately requires controlled tests of `CreateNamedPipeW`, `ConnectNamedPipe`, `CreateEventW`, `ReadFile`/`WriteFile`, `CancelIoEx`, `GetOverlappedResult`, `DisconnectNamedPipe`, and `CloseHandle`, including cancellation races and close failures. SCM service identity, service SID, Named Pipe DACL, Guardian crash/restart, and cross-process end-to-end evidence remain separate W-14/H-02 gates.

Until those gates are independently tested, report M-01 as `FAIL / OPEN`, H-02 as `FAIL / OPEN`, and W-13/W-14 as `NOT TESTED` where no current evidence exists.
