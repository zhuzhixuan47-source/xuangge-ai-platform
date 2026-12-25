# H2-B Guardian Recovery Supervisor r1

Status: offline integration checkpoint only. This is not an SCM service and has no concrete Win32 adapter.

## Scope

- Added `GuardianLedger.non_closed_requests()` to expose immutable request snapshots in stable order without exposing native handles.
- Added `GuardianRecoverySupervisor` with explicit STOPPED, RECOVERY_ONLY, READY, and STOPPING states.
- Startup enters RECOVERY_ONLY before calling `recover_after_restart()`. The supervisor does not report READY until every non-CLOSED request has been reconciled and the ledger active count is zero.
- Reconciliation requires an exact four-resource evidence bundle from an injected `TrustedGuardianOSAdapter`; the ledger independently verifies adapter signatures, request identity, resource kinds, and recovery generation.
- Failed, incomplete, or invalid OS evidence leaves the request quarantined, capacity reserved, and supervisor RECOVERY_ONLY. Retrying reconciliation does not advance the generation and never replays a handler.
- Empty-ledger recovery now releases the precommitted reconciliation gate inside the recovery transaction; this avoids permanently blocking new reservations when there are no outstanding resources to reconcile.

## Explicit non-goals / production boundary

- No SCM registration, service start/stop, service SID provisioning, ACL or firewall changes.
- No concrete Win32 process, Job, Pipe, Event, OVERLAPPED, termination, or handle-close implementation.
- No production key custody, DPAPI/CNG/TPM integration, authenticated IPC, Worker creation, handler execution, real API, trading, or funds access.
- Existing `GatewayServiceHost` remains a separate offline Gateway-side orchestration prototype; it is not represented as the independent Guardian process and its current CreateProcess/Job ordering is not approved as a production boundary.

## Validation results

- Guardian Ledger + Recovery Supervisor focused suites: **32/32 PASS**.
- Full offline unittest suite on the working tree: **423/423 PASS**, 0 failures, 0 errors; `ResourceWarning` and `SyntaxWarning` treated as errors.
- `compileall -q src tests`: PASS.
- Independent ZIP extraction: 128/128 entries.
- Independent extracted copy `compileall -q src tests`: PASS.
- Independent extracted copy full unittest suite: **423/423 PASS**, 0 failures, 0 errors; `ResourceWarning` and `SyntaxWarning` treated as errors.
- ZIP CRC, path safety, and sensitive-file exclusion: PASS.

This checkpoint remains an offline contract/supervisor milestone only. It does not close M-01 or H-02 and does not authorize service installation or production execution.
