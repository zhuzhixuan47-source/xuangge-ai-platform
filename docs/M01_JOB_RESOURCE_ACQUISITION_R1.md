# M-01 Job Resource Acquisition — Round 1

## Scope

This round extends the single-owner acquisition token from Process/native process results to Job Object factory results. It remains an offline/Fake-API engineering increment; it does not close M-01 overall.

## Changes

- `ResourceAcquisition.resource` is now a read-only property backed by `_resource`; callers cannot replace the acquired object through the public attribute.
- `_WindowsJob` creates its acquisition token immediately after `CreateJobObjectW` returns a valid handle. If Job configuration fails and cleanup cannot be confirmed, the exception carries the partial acquisition to the adapter.
- `Win32GatewayHostAdapter` adopts a Job's existing acquisition token rather than creating a parallel token. Injected factories that return a wrapper without a token are wrapped immediately on return.
- A factory exception carrying `SuspendedProcessAcquisitionError.acquisition` is transferred to the Adapter owner and quarantined.
- Invalid handles and duplicate numeric handles remain quarantined. A duplicate handle alias is never closed by the new wrapper.
- Normal Job close releases the acquisition only after `close_handle_confirmed()` returns true. Failed close keeps the Job and acquisition reachable for retry.
- Added tests for read-only resource reference, factory exception with partial acquisition, token transfer without duplication, confirmed close, close failure, and duplicate alias quarantine.

## Verification

- Process + Gateway Adapter + legacy isolated-worker focused tests: 48/48 PASS.
- Full offline unittest suite: 358/358 PASS (Python 3.12.10; ResourceWarning and SyntaxWarning treated as errors).
- `compileall -q src tests`: PASS.
- All tests use Fake APIs / offline test fixtures. No production Worker, Job Object, Named Pipe, Windows service, or Guardian was created or started in this round.

## Boundaries still open

- The default `_WindowsJob` now exposes partial ownership for the explicit Job-configuration cleanup failure path. This is not proof that every possible Python allocation/exception immediately after `CreateJobObjectW` is recoverable; native allocation-to-token construction remains a very narrow boundary that needs lower-level API seam tests.
- Factory contracts outside the default `_WindowsJob` must attach an acquisition to an exception if they allocate an OS resource and then raise before returning.
- Pipe creation, connection wrapper construction, OVERLAPPED event ownership, and cross-process durable Guardian ledger are not yet integrated into the same acquisition contract.
- The unresolved queue is still in-process memory only. There is no crash-surviving Guardian ledger or SCM Guardian.
- M-01 overall remains OPEN / FAIL. H-02 remains PARTIAL / FAIL; W-04 remains FAIL; W-13 remains NOT TESTED; W-14 remains FAIL / NOT CLOSED.

## Safety

Production service registration/start, real Worker creation, real Named Pipe creation, ACL/firewall/port changes, public exposure, real model API calls, Make execution, trading, and payment remain disabled and were not performed.
