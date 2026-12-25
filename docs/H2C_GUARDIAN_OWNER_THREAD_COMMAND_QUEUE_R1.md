# H2-C Guardian Owner Thread / Command Queue r1 ? P1 reconciliation

Status: OFFLINE IN-PROCESS COMPOSITION PRIMITIVE. NOT CONNECTED TO GuardianServiceHost OR PRODUCTION RESOURCE ADAPTERS.

## Design correction

The initial r1 implementation exposed `_handlers` and `_guard` as ordinary instance fields and used a callable `_set_state()` method. The independent audit demonstrated that these allowed direct queue bypass and state-machine bypass. The P1 reconciliation removes those fields and the setter method. The public facade now stores only command/state/start/stop callables, a Thread reference, and immutable timeout values. Handler map, queue, state cell, guard local, and worker synchronization objects are captured by the worker/composition closures and are not exposed as `_handlers`, `_guard`, `_queue`, or mutable state fields on the facade. There is no `_set_state()` method.

This is encapsulation against ordinary API/field access, not a security boundary against hostile Python reflection, function-closure introspection, `object.__setattr__`, native memory access, or code execution in the same interpreter. Handlers and acquire callback remain trusted composition code. A true untrusted-caller boundary requires a separate Guardian process and data-only authenticated IPC; that process architecture is not implemented here.

## Lifecycle and ownership semantics

1. A dedicated Python thread calls `acquire_guard`, checks `was_abandoned`, runs `reconcile_with_observer()` when required, verifies ownership, and only then publishes READY.
2. The public facade accepts only allowlisted command names and data arguments. Handler references and native Guard references are not public fields. The owner thread checks Guard ownership before and after each handler.
3. Any handler exception, failed ownership check, failed/unknown acquisition, failed reconciliation, or startup timeout fences the facade and rejects pending work.
4. **FENCED workers park instead of returning.** A Windows mutex is owned by a kernel thread, not by a Python object reference. Returning from the owner thread would terminate that thread and cause Windows to abandon/release its mutex ownership. The worker therefore remains alive and performs no further operations. Process exit is the crash boundary; the next process must use WAIT_ABANDONED plus durable identity reconciliation.
5. A FENCED state does not by itself assert that the mutex is still owned: if an ownership check failed or a native call's outcome is uncertain, state is fail-closed and the exact OS ownership is UNKNOWN. `OWNERSHIP_UNKNOWN` is explicit for failed release/close outcomes.
6. Stop uses one monotonic deadline for the entire drain/release sequence. It first transitions READY?DRAINING under the same lock as submit. It rejects new work, drains accepted work, and only after positive drain confirmation atomically commits `RELEASE_IN_PROGRESS` plus release authorization. This is the non-cancellable commit point, before waking the owner thread.
7. Drain timeout cancels release authorization, enters FENCED, and leaves the worker alive. No queued work is executed after FENCED.
8. Once release begins, it cannot safely be cancelled. If the caller deadline expires while ReleaseMutex/CloseHandle is in progress, `stop()` reports `RELEASE_IN_PROGRESS` / outcome UNKNOWN; it does not claim release was cancelled or that the mutex remains held. The owner thread continues the native call. Successful release+close transitions to STOPPED; an exception transitions to OWNERSHIP_UNKNOWN and parks the worker.
9. All facade slots are initialized in the constructor, including `_thread`; ordinary reassignment is write-once rejected. Thread-start failure is separately fenced.

## Test coverage

`tests/test_guardian_owner_thread.py` covers dedicated-thread affinity, Fake Win32 adapter call affinity, abandoned reconciliation ordering, absent/failed reconciliation, direct facade field/setter bypass absence, bounded allowlist queue, submit/stop races, drain-before-release, drain timeout, handler failure, ownership uncertainty, release failure, release timeout/unknown outcome, worker thread retention, startup timeout, Thread.start failure, and initialized-slot reassignment resistance.

All verification is offline/Fake API. It does not establish real Windows Kernel, TPM, SCM, Named Pipe, process isolation, or production Guardian acceptance. No production service or resource is started or created.
