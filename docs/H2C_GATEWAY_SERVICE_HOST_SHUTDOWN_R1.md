# H2-C Gateway Service Host Shutdown Contract R1

## Scope

This change adds an explicit, idempotent shutdown contract to the existing offline/injected `GatewayServiceHost`. It does not install or start a Windows service and does not activate the production Gateway/Guardian composition.

## Contract

- `launch_worker()` and `complete_worker()` are serialized against `shutdown()` by a host lifecycle lock. A launch already in progress finishes its registration/rollback path before shutdown snapshots records; a later launch is rejected.
- `shutdown()` permanently closes the host to new Worker launches, moves remaining RUNNING records to QUARANTINED, and performs one serialized cleanup pass.
- Cleanup order remains fail-closed: establish Worker termination (and Job active-process count zero where a Job exists), disconnect and close Pipe, close Job, then close Worker handles.
- A resource is removed from its record only after the adapter confirms that resource is closed. Any uncertain or failed resource remains reachable in a QUARANTINED record.
- Repeated `shutdown()` calls retry unresolved resources. Confirmed-closed handles are not closed again because their record fields are retired only after confirmation.
- Return value is `(recovered_records, remaining_quarantined_records)`. A concurrent maintenance pass may cause a call to report remaining work without waiting; calling shutdown again is safe.

## Verification

- Focused `test_gateway_service_host`: 27/27 PASS.
- Covers active Worker teardown ordering, idempotence, launch rejection after shutdown, cleanup failure retention/retry, and shutdown racing an in-flight launch.

## Boundaries / OPEN

- This is an injected API contract; FakeHostApi tests do not prove production SCM or Guardian behavior.
- No independent Guardian process, durable cross-process resource ledger, authenticated production IPC, TPM owner generation, Service SID activation, or production service registration/startup is added.
- No production service was started; no SCM, ACL, TPM, firewall, credentials, network endpoint, or system configuration was changed.
- H2-C remains FAIL / OPEN pending the outstanding production security and cross-process ownership work.
