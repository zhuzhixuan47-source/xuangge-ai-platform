# H2-C Guardian Snapshot Consistency R1

Date: 2026-12-21

## Finding

GatewayServiceHost.snapshot() copied mutable GuardianRecord instances while holding _lock, but several completion and cleanup paths mutated the same fields outside that lock. A snapshot could therefore observe a partially published lifecycle transition, such as the completion reason changing while state still appeared as COMPLETING, or resource cleanup fields being observed between related updates.

This was a snapshot-consistency defect, not evidence that a native handle had already been lost.

## Change

All mutable GuardianRecord field writes that can occur after record publication now synchronize with the same _lock used by snapshot():

- Completion publishes termination_confirmed under the lock and publishes reason + state=QUARANTINED as one atomic in-memory update.
- Quarantine retry publishes termination confirmation, Pipe disconnect confirmation, Pipe handle retirement, Job handle retirement, and Worker-handle close status under the lock.
- Native API calls remain outside _lock; only the resulting state publication is synchronized. A snapshot taken while a native close is in progress therefore retains the conservative pre-confirmation handle value.
- Existing lifecycle/cleanup lock order and native cleanup ordering are unchanged.

## Regression test

Added test_snapshot_waits_for_atomic_completion_state_publication. A deterministic threading.Event gate pauses the completion state publication between the reason and state assignments. A concurrent snapshot must wait for the publication lock and then observe the matching QUARANTINED state and completion reason. Cleanup is separately gated so the snapshot can be inspected before the record is retired.

## Verification

- Gateway Service Host focused suite: 37/37 PASS.
- Python 3.12 compileall (src tests tools/probes): PASS.
- Full offline unittest suite: 850/850 PASS, exit code 0 (34.59s). The existing CLI argparse diagnostic still rejects the invalid action payment; it does not affect the suite result.
- Backup ZIP: backups/h2c_guardian_snapshot_consistency_r1_20261221.zip, 3 entries, 12,387 bytes, CRC PASS, SHA-256 44ae8f6e7386258e78e843dee3cc4e66e5555a41a17b229c1468788b89659642.
- Member SHA-256: source d2956e61d6e8b9dafeaf2d3de26ccb943ce02498f201ee4aefec32d02082c1ef; tests 266386ce56c4887da92c700c3b763b54dbb59687b5617412569c5ab532d3e0ce; doc 3768b03c80ffbe0c0d8c2792d5a563e1eae32a62c3798ce44e31c887064ad838.

## Scope and limitations

- This is an in-process snapshot synchronization guarantee; it does not add persistent Guardian state or recovery after the host process crashes.
- Tests use Fake/injected APIs and do not constitute production Windows, Guardian, or SCM acceptance.
- No service was started, no Guardian was registered, and no SCM/ACL/TPM/system configuration was changed.
- H2-C overall remains FAIL/OPEN pending independent audit and production-boundary acceptance.

[executed on device: WIN-BMTRBLRNUMO (3f2a9064-f9c3-46ce-8aea-470820b43550)]
