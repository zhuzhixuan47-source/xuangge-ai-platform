# H2-C Windows Mutex / Process Observer Adapter r1

## Scope

This increment adds narrow Win32 adapter implementations behind injectable protocols:

- `WindowsGlobalMutexGuard`: opens a named `Global\\` mutex, waits for ownership, records the acquiring Windows thread ID, and permits ownership assertions/release only from that same thread.
- `WindowsProcessInstanceObserver`: opens a process with `SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION`, checks liveness, reads the process creation FILETIME, checks liveness again to close the query race, and classifies `MATCH`, `PID_REUSED`, `NOT_FOUND`, or `UNKNOWN`.

## Safety invariants

- Mutex acquisition timeout closes only an unowned handle. `WAIT_ABANDONED` means the mutex was acquired and is explicitly surfaced as `was_abandoned`; it is not proof that takeover is safe. The caller must reconcile the persisted prior process identity before owner operations.
- Mutex ownership is thread-affine. A different thread cannot assert or release it.
- If `ReleaseMutex` fails, the guard is permanently poisoned, no further owner operation is permitted, and the handle is deliberately retained rather than silently closed.
- If handle close fails after successful release, the operation reports failure and the guard remains poisoned; it is not reported as a clean lifecycle completion.
- The process observer never accepts a caller-provided `exited` flag. `MATCH` requires both a live process handle and an exact creation FILETIME match. A different creation FILETIME yields `PID_REUSED`; a signaled/nonexistent process yields `NOT_FOUND`; access denied, unexpected wait results, and API errors yield `UNKNOWN`.
- Owner/Guardian instance IDs are validated as durable record labels. Win32 process APIs prove PID plus creation FILETIME; they do not independently attest application-level instance IDs. Do not claim stronger identity proof without a separate authenticated process handshake.

## Explicit non-goals

This increment does not create or start a Windows service, SCM entry, Worker, Job, Named Pipe, IPC listener, TPM NV index, or production resource lease. It does not change ACLs, firewall, BCD, ports, or network settings. It does not integrate the adapter into `GuardianServiceHost` or `GuardianTpmOwnerGenerationCoordinator` yet. No real mutex or process observation is invoked by the offline tests.

## Verification

The new adapter is exercised through injected fake Win32 API boundaries on the development host. These tests validate state transitions and failure handling, not the behavior of the Windows kernel or production deployment. Real Win32 smoke testing and integration remain a separately gated acceptance stage.


## P1/P2 remediation increment (2026-12-19)

### WAIT_ABANDONED reconciliation gate

- A mutex handle/thread ownership proof is now distinct from owner-operation permission.
- `assert_mutex_held_by_current_thread()` is the narrow low-level proof used only to permit reading the durable prior identity and querying the process observer.
- `assert_owned_by_current_thread()` is the owner-operation gate. For `WAIT_ABANDONED`, it remains closed until `complete_reconciliation()` receives the exact `ObserverDisposition.NOT_FOUND` or `ObserverDisposition.PID_REUSED` enum.
- `MATCH`, `UNKNOWN`, untyped values, and absent prior identity cannot open the gate. Failed reconciliation poisons the guard. Release also requires the operation gate, so an unreconciled abandoned mutex is not silently released.
- `TpmOwnerGenerationCoordinator` uses the low-level proof only for the initial durable-record/observer reconciliation phase, invokes the explicit completion method after a safe observer disposition, then re-checks the owner-operation gate before TPM access. An abandoned mutex with UNOWNED/missing prior identity cannot reach TPM.

### Duplicate acquire / partial acquisition management

- Process-local registry is keyed by case-folded Global mutex name and reserves the name before CreateMutex/Wait. A second acquire is rejected, including same-thread recursion that would otherwise create independent Guard instances.
- Registry entries are removed only after a safe non-acquired failure cleanup or a fully successful release and handle close.
- If Wait succeeded but current-thread identity lookup fails or returns an invalid DWORD, the acquired handle is retained in an explicit quarantine registry entry; it is not released/closed or lost. This is intentionally fail-closed and requires process-level recovery rather than unsafe guessed ownership.
- ReleaseMutex/CloseHandle failure retains the Guard in the registry, preventing a second local Guard from claiming the same logical owner.

### Observer contract and cleanup

- `WindowsProcessInstanceObserver.query()` now returns the exact `guardian_tpm_anchor.ObserverDisposition` enum required by `TpmOwnerGenerationCoordinator`; it is directly injectable without a wrapper or result-type mismatch.
- `query_detailed()` remains available for diagnostics and returns `ProcessIdentityResult` metadata. The coordinator-facing `query()` returns only the typed disposition.
- PID is constrained to unsigned DWORD range 1..0xFFFFFFFF. Expected and observed creation FILETIME are constrained to unsigned 64-bit range.
- `last_error()` exceptions return UNKNOWN.
- Process handle CloseHandle False/exception changes the disposition to UNKNOWN and retains the handle in a retry queue. `pending_close_count` exposes outstanding handles; `retry_pending_closes()` retries cleanup. A cleanup failure can never be reported as MATCH/NOT_FOUND.

### Deterministic tests and verification

- Windows Mutex / Process Observer focused tests: 22/22 PASS. Added deterministic cases for abandoned gate, accepted/rejected reconciliation dispositions, duplicate case-insensitive acquire, thread ID query failure after acquisition, exact Coordinator enum type, last_error exception, PID/FILETIME bounds, observed FILETIME overflow, CloseHandle False/exception and retry.
- TPM Coordinator focused tests: 19/19 PASS, including unchanged pre-increment/pre-commit mutex fencing.
- Full offline suite after this increment: 554/554 PASS; warnings-as-errors compileall PASS.
- These remain injected Fake API / offline SQLite tests. No real Win32 API, real Global Mutex, TPM, SCM, Worker, Job, Named Pipe or production Guardian integration was run or enabled.


## 2026-12-19 P1 reconciliation provenance / P2 lifecycle hardening

- Removed the public bare-enum `complete_reconciliation(disposition)` path. The Windows guard now exposes `reconcile_with_observer(observer, owner_store=...)`; it reads the prior ACTIVE/RELEASE_INTENT identity directly from the injected durable Owner Store and invokes the Observer itself. No caller-supplied PID, FILETIME, owner ID, guardian ID, or enum can directly open the gate.
- The Observer query is performed by the current Guard instance while its exact Mutex acquisition and original thread instance are verified. The query arguments are taken from the durable record: PID, process creation FILETIME, owner instance ID, and Guardian instance ID. Missing, UNOWNED, malformed, MATCH, UNKNOWN, or untyped results keep the gate closed. NOT_FOUND/PID_REUSED alone open it.
- MATCH/UNKNOWN no longer poison the Guard; the gate remains FENCED and a later Observer query may reconcile after process exit. Actual Mutex ownership loss and ReleaseMutex failure remain permanently poisoned.
- Pending CloseHandle registry now uses a re-entrant lock for enqueue, count, and retry operations. Concurrent query/retry cannot race list replacement or lose pending handles.
- Guard now retains the original Python Thread object and requires object identity plus liveness in addition to the Win32 thread ID, preventing transfer to a different thread even if the DWORD ID is reused. This is a conservative in-process lifecycle fence; actual Windows thread-ID reuse remains untested on Kernel.
- New targeted tests: Windows Mutex/Observer 28/28 PASS; TPM Coordinator 19/19 PASS; warnings-as-errors compileall for changed modules/tests PASS. The previous full 554 baseline was deliberately not rerun.
- Validation uses injected Fake APIs and offline SQLite/test doubles only. No real Win32, TPM, SCM, Named Pipe, production Guardian, network, ACL, firewall, or service operations were performed.

- Additional provenance hardening before packaging: the Observer and Owner Store references are now fixed on the Guard at `acquire()` time (`reconciliation_observer` and `owner_store`); `reconcile_with_observer()` takes no arguments. A caller holding the Guard cannot supply a different Observer, Store, PID, identity tuple, or enum at reconciliation time. Composition must bind the trusted Observer and durable Store when acquiring the Guard; an abandoned Guard without these dependencies remains FENCED.


## 2026-12-19 P1 provenance immutability + ownership-loss poison remediation

- Supersedes earlier reconciliation interface descriptions above: `complete_reconciliation()` is absent; `reconcile_with_observer()` takes no arguments.
- `WindowsGlobalMutexGuard` now uses `__slots__` and a frozen acquisition binding. At `acquire()` time it captures the bound `OwnerStore.get_owner_record` and `Observer.query` callables before creating/acquiring a native mutex. Reassigning dependency attributes, replacing the binding, or monkey-patching the Observer/Store instance methods after acquisition does not replace the callables used by this Guard. This protects against ordinary same-process object mutation; it is not a security boundary against arbitrary hostile Python/native code in the same process (for example, deliberate `object.__setattr__` abuse). The injected composition remains trusted.
- The prior identity is read by the captured bound Store method and passed to the captured bound Observer method. Only exact `NOT_FOUND` / `PID_REUSED` can open the abandoned gate; MATCH/UNKNOWN remain fenced and retryable.
- Any mismatch between the current Win32 thread ID and the acquisition thread ID now permanently poisons the Guard. The original Python Thread object mismatch or dead-thread condition also permanently poisons it. Restoring a simulated DWORD ID cannot recover a poisoned Guard; no release or owner operation is allowed.
- Added deterministic negative tests for post-acquire dependency field replacement, frozen binding replacement, Observer/Store instance method monkey-patching, and thread-ID mismatch followed by numeric ID restoration.
- Focused Mutex/Observer suite: 30/30 PASS. TPM Coordinator suite: 19/19 PASS. Final full offline suite against the packaged source: 562/562 PASS; warnings-as-errors compileall PASS both on the working tree and the independently extracted package.
- Verification remains Fake API / offline test-double coverage only. No real Win32 Kernel Mutex, real process handle, TPM, SCM, Named Pipe or production Guardian service was exercised or enabled.


## 2026-12-19 P1-03 Guard state-slot write protection remediation

- Chat5 independently found that `__slots__` does not make declared slots immutable: ordinary assignment to `_reconciled=True` opened an abandoned gate, and replacing `_owner_thread` while clearing `_poisoned` bypassed dead-thread poisoning.
- Remediation: `WindowsGlobalMutexGuard.__setattr__` now makes every initialized slot write-once, not only the reconciliation binding. This covers API/name/handle, owner thread identity, abandoned state, reconciliation binding, and released/poisoned/closed/reconciled flags. Constructor initialization remains possible because each slot is assigned once. Internal state transitions use explicit `object.__setattr__` only at the validated transition sites inside Guard methods.
- Added three focused regression tests: all security/identity slots reject normal reassignment; an abandoned gate cannot be opened by `_reconciled=True`; a dead owner thread cannot be replaced and its poison flag cannot be cleared.
- Mutex/Observer suite: 33/33 PASS. Full offline suite: 565/565 PASS. `-W error` compileall for all `src` and `tests`: PASS.
- This remains an ordinary Python object integrity boundary, not a defense against arbitrary hostile code executing in-process (which can deliberately use `object.__setattr__`, reflection, or native memory manipulation). The composition and Guard methods remain trusted code.
- No real Win32 Kernel Mutex, TPM, SCM, Named Pipe or production Guardian service was exercised or enabled.
