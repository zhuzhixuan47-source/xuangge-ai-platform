# H2-C Worker Token Transfer Interruption Quarantine R1

Date: 2026-12-21

## Finding

Worker acquisition ownership crosses three boundaries: launcher -> Worker factory -> Gateway adapter. Two adapter boundaries and the launcher's initial transfer were not fail-closed:
- A returned Worker process could lose its adapter owner registration if worker_factory -> adapter transfer raised.
- A factory exception carrying a partial acquisition could have its transfer exception escape before the unresolved record was committed.
- The launcher's launcher -> worker_factory transfer could raise before the acquisition token was attached to a structured exception, losing the only handoff reference.
- The Worker factory exception cleanup path could allow either launcher -> worker_factory transfer to interrupt local cleanup or native cleanup before an owner-bearing exception was propagated.

## Changes

- Gateway adapter catches BaseException around the factory call and returned-process token adoption.
- Transfer failure creates an unresolved owner record retaining the process/token strong references and setting handle_alias=True; maintenance therefore does not close native handles or release a token whose owner transfer was not proven.
- When a factory exception carries a token already owned by worker_factory, a successful adapter transfer preserves the existing partial_process cleanup/retry path. Failed or incomplete transfer is quarantined and never automatically cleaned.
- Non-Exception interruptions are re-raised only after the unresolved record is committed; ordinary exceptions become GatewayHostError.
- WindowsSuspendedProcessLauncher.create now wraps launcher -> worker_factory transfer failures in SuspendedProcessAcquisitionError carrying the original acquisition and transfer error.
- create_suspended_worker_process captures transfer failures at both exception-token and returned-native-token handoff points, continues local FD/stream cleanup, and raises an acquisition-bearing handoff error before any native cleanup when ownership transfer remains uncertain.

## Regression coverage

- Gateway adapter returned Worker token transfer raises KeyboardInterrupt: record committed before propagation; process/token references retained; maintenance does not close or release.
- Gateway adapter factory exception token transfer raises RuntimeError: unresolved owner is retained and maintenance does not release.
- Launcher -> Worker factory transfer raises KeyboardInterrupt: SuspendedProcessAcquisitionError retains the exact native result token and transfer error.
- Existing successful transfer and partial-result retry behavior remains covered.

## Verification

- Suspended Process + Gateway Adapter focused suites: 81/81 PASS.
- Python 3.12 compileall (src, tests, tools/probes): PASS.
- Full offline unittest suite: 838/838 PASS, exit code 0 (34.428s).
- The suite still emits an existing CLI argparse diagnostic for invalid action payment; final unittest result is 838 tests OK, exit 0. This unrelated output noise remains a follow-up.

## Limits

Quarantine is in-process only and does not survive owner-process crash. It does not prove Windows HANDLE final state. Fake/injected API tests are not production Windows, Guardian, or SCM acceptance. No service was started or registered and no SCM/ACL/TPM/system configuration was changed. H2-C remains FAIL/OPEN.
