# H2-C Worker Close / Token / Registry Retirement Single-Flight R1

## Finding
`Win32GatewayHostAdapter.close_worker_handles()` previously had no per-worker close transaction fence. Two concurrent shutdown/maintenance callers could both pass the reader-thread checks and race `close_thread_handle()`, stream close, process-handle close, acquisition-token release, and `_workers` registry retirement. The worker wrapper's numeric HANDLE transitions are not themselves a cross-caller single-flight guarantee.

## Change
- `_WorkerState` now owns a per-worker `close_lock`.
- `close_worker_handles()` takes the lock non-blocking; a concurrent caller returns `False` without touching any stream, native handle, token, or registry entry.
- The winning caller performs the complete existing close → acquisition release → registry retirement transaction under that lock; lock release is guaranteed in `finally`.
- Existing stdout-reader completion/join fence remains before stdout closure.

## Deterministic regression
A two-thread test blocks the first caller inside process-handle close, invokes a second close concurrently, and verifies:
- second caller returns `False` while the first owns the transaction;
- native process-handle close callback is entered exactly once;
- acquisition token remains unreleased and worker registry entry remains present while close is in flight;
- after the first caller commits, token is released and registry entry is retired;
- no second native close occurs.

## Validation
- Gateway Adapter focused suite: 38/38 PASS.
- Python 3.12 compileall `src tests tools/probes`: PASS.
- Full offline suite: 812 tests PASS, exit 0 (33.206s).

## Limits
The lock is in-process only; it does not survive adapter/process crash and does not provide durable Guardian ownership or recovery. This fake-process concurrency regression is not proof of production SCM/Guardian behavior. Stream close side-effect/exception behavior and cross-process owner recovery remain separate review items. H2-C remains FAIL/OPEN. No service registration/start, SCM/ACL/firewall/TPM/credential/network/system configuration changes were made.
