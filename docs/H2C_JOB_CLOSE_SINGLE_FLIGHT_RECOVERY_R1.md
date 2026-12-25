# H2-C Job Close Single-Flight Recovery R1

Date: 2026-12-21

## Finding

A follow-up concurrency review of the newly added Job native-close commit state found a race in `close_job()`: two callers could both read `_job_close_committed == False` under the registry lock, release that lock, and then concurrently invoke `job.close_handle_confirmed()` on the same numeric HANDLE. The commit marker protected retry sequencing but did not serialize concurrent close transactions.

## Fix

- Added an adapter-lifetime `_job_close_locks` map keyed by numeric Job HANDLE.
- Each `close_job()` call claims the per-handle lock nonblocking before reading state or touching native/token resources.
- A concurrent caller returns False while another close transaction owns the lock.
- The lock covers native close, native-close commit, acquisition-token release, and both registry retirements.
- Lock objects are retained for the adapter lifetime to avoid lock replacement races with concurrent callers. This is bounded by the number of distinct Job handles seen by one adapter instance.

## Regression coverage

A deterministic two-thread test blocks the first native close, calls `close_job()` concurrently, and verifies:
- the second caller returns False without waiting or issuing another native close;
- the acquisition token and both registry entries remain until the first transaction resumes;
- the first caller closes/releases/retires exactly once;
- native close call count remains one.

## Validation

- Gateway Adapter suite: 49/49 PASS.
- Python 3.12 compileall for `src tests tools/probes`: PASS.
- Full offline unittest suite: 831 tests PASS (34.122s, exit 0).
- Fake/injected concurrency tests do not establish production Windows/Guardian/SCM behavior.

## Safety boundary

No service was started or registered; no SCM, ACL, firewall, TPM, credentials, network endpoint, system configuration, payment, or trading action was performed. H2-C remains FAIL/OPEN pending independent review and production-boundary work.
