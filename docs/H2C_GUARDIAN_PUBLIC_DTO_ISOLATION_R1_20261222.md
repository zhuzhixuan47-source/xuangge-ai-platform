# H2-C Guardian Public DTO Isolation R1

## Scope
Freeze the existing public API boundary for launch_worker() and snapshot(). This is a packaging checkpoint, not a claim that this turn introduced the implementation.

## Implementation evidence
- WorkerLaunchResult is a frozen dataclass containing only request/handler identifiers, worker PID, pipe name, and lifecycle state. launch_worker() returns this DTO rather than a live Guardian record.
- GuardianSnapshot is a frozen dataclass containing scalar metadata and boolean pending flags. snapshot() constructs these DTOs while holding the host lock; it does not return Guardian records, suspended-worker objects, pipe connections, or native handle values.
- Regression tests assert immutability and absence of Guardian resource attributes on both public return types.

## Validation
Command (PowerShell):
Set-Location project-root; $env:PYTHONPATH='src'; py -m unittest discover -s tests -p 'test_gateway_service_host.py' -v

Result: **40/40 PASS**, 0.185 seconds (observed in the current workspace).

## Not tested / limitations
- Python compileall: NOT TESTED in this checkpoint.
- Full offline suite: NOT TESTED in this checkpoint.
- Real Win32 / Guardian / SCM acceptance: NOT TESTED.
- Fake/injected API tests do not establish production Windows acceptance.
- H2-C overall remains FAIL / OPEN.
