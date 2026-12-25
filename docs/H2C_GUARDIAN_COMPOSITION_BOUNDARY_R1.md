# H2-C Guardian Composition Boundary (P0-F) r1

Status: OFFLINE CONTRACT LAYER COMPLETE; no production Listener, SCM,
TPM or Win32 adapter is implemented or started. Production Listener
startup still requires Cameron's separate explicit approval (H2-D).

## Scope and boundary definition

P0-F is the composition boundary between `GuardianCompositionRoot`,
`GuardianServiceHost`, the dispatch readiness gate / `GuardianDispatcher`,
the resource recovery supervisor, the owner fence / OwnerThread, and the
injected `GuardianIpcListener` protocol. The authoritative ownership
decision remains H2C_GUARDIAN_GATEWAY_OWNERSHIP_DECISION.md (Guardian sole
OS-resource owner; Gateway never receives handles; old GatewayServiceHost
is a frozen historical prototype and is not composed here).

Ownership summary:

| Component | Owned by | Lifetime |
| --- | --- | --- |
| Owner fence + dispatch-only OwnerThread | caller constructs, root composes | one-shot |
| Authorization / Guardian ledgers | caller constructs, root reads/reconciles | caller closes |
| Dispatch gate + Dispatcher | root creates gate; gate creates Dispatcher after lease + proof | one-shot, irreversible stop |
| Resource recovery supervisor | caller constructs; root binds its fence callback (single-binding enforced) | quarantine latch durable |
| ServiceHost | root creates | one-shot via root |
| Listener (protocol only) | caller injects; host starts/stops | bounded stop, observable surface |
| Session authority / key provider | caller injects | caller-owned |

## Already covered before P0-F (G-01..G-11, do not regress)

- Listener protocol timeout/state/in-flight semantics; bounded stop with
  timeout escape and in-flight stop-thread reuse (G-01).
- AcceptedConnection accept/close race (G-02).
- Stop order listener -> gate -> supervisor -> lease release, every step
  attempted, errors aggregated (G-03).
- CompositionRoot explicit one-shot; fence-before-future-completion (G-04).
- owner_fence_lost per-step observability and retry (G-05).
- OwnerThread concurrent stop/drain, OwnerFence budget mapping,
  PipeHandleOwner maintenance, bundle binding, legacy overlapped bounds,
  BaseException compensation (G-06..G-11).

## Gaps found and fixed in P0-F

1. **Listener observability was defined but never enforced or read.**
   The host constructor accepted a listener with only start/stop, and
   `report().accepting_requests` claimed acceptance from the host's own
   flag even if the listener had silently died. Fix: composition-time
   validation of `state`/`accepting`/`in_flight_connections` types;
   every report defensively surfaces `listener_state`,
   `listener_accepting`, `listener_in_flight_connections` (unobservable
   reads as None, fail-closed); `accepting_requests` requires
   `listener_accepting is True`; after `listener.start()` the host
   verifies ACCEPTING/accepting before publishing READY, otherwise it
   compensates with a bounded stop and fails closed.
2. **Late fence notification resurrected a cleanly stopped host.**
   `owner_fence_lost()` after a clean stop (lease released, listener
   stopped) flipped STOPPED -> FENCED and re-stopped components. Fix:
   no-op when STOPPED with no lease and no started listener; a durable
   quarantine is still caught by start()'s preexisting-fence check.
3. **Fenced lease reconciliation was unreachable in-process.**
   stop() refuses FENCED, owner_fence_lost() never releases a stale
   lease, and clear_quarantine_fence_after_audit() required the lease to
   already be reconciled. Fix:
   `reconcile_fenced_lease_after_audit(audit_record_id=...)` drops the
   reference WITHOUT release (a stale lease is never released), only
   when every fence step is confirmed, and records the audit id in the
   report. Clearing the fence remains the separate audited step.
4. **Composition boundary hid host capabilities.** Root had no
   `report()` and `stop()` could not pass the bounded-stop budget.
   Fix: `GuardianCompositionRoot.report()` and
   `stop(timeout_seconds=...)` passthrough. start() from RECOVERY_ONLY
   now points at retry_recovery() instead of a generic state error.

## Contract tests added

`tests/test_guardian_composition_boundary.py` (offline, Linux-green):
listener protocol enforcement and invalid-surface rejection, report
accept-surface observability, silently-dead listener, unobservable
surface fail-closed, start-without-accepting compensation, fence after
clean stop / before start no-op, fenced-lease reconciliation path and
its guards, and full cross-component fault matrices: every start-path
component failure, every subset of stop-step failures, and every subset
of fence-step failures (all steps attempted in order, lease released
only when every step confirmed, stale lease never released, retry
confirms). Root report/stop-timeout assertions were added to the
existing Windows composition test.

## Explicit non-claims / NOT TESTED (H2-D)

- No production Guardian Listener / accept worker implementation exists;
  the protocol and Fake doubles prove nothing about Named Pipe ACLs,
  mutual authentication, or real accept/drain behavior.
- No SCM registration/start, service SID, TPM attestation, durable
  cross-process owner fence, or Win32 resource operation is implemented
  or tested here.
- Asynchronous listener failure detection (health monitoring that fences
  the host when a real listener dies) is a production-listener duty
  stated in the protocol contract; only the observable surface and
  fail-closed reporting are proven offline.
- Gate RECOVERY_ONLY (unknown/quarantined dispatch outcome) remains
  terminal in-process by design: retry never replays; recovery is a
  fresh composition after audit. This is intentional, not a gap.
- A stop() whose lease release stays unconfirmed remains FAILED with
  the lease retained and stop() retryable; reconciling that path
  without a fence is not provided (fail-closed).

## P0-F verdict

PASS for the offline composition contract layer. Next in sequence:
P0-G full fault matrix + independent read-only audit, then H2-D real
Windows acceptance only with Cameron's separate approval.
