# H2-C Guardian Authorization Database Path Resolution — WAL Lock / Barrier Specification r6

Status: DESIGN ADDENDUM ONLY. Read together with `H2C_GUARDIAN_DATABASE_PATH_RESOLUTION_IMPLEMENTATION_SPEC_R3.md`. This document supersedes r3 section 4.4.3 and r4 sections 3, 4.2, 6, and 7 for the xShmLock connection-call contract and per-slot ownership rules only. No production code, Native API, SQLite VFS, ACL, TPM state or Windows configuration is changed. H2-C remains FAIL / OPEN.

## 1. Scope and source pin

This addendum closes the ambiguity identified by the independent r3 review: exact WAL lock-slot layout, accepted `xShmLock` arguments, Windows lock primitive, local-process coordination, failure behavior and the `xShmBarrier` memory-ordering primitive.

The first implementation target remains a single pinned SQLite amalgamation and `sqlite3_io_methods.iVersion=2`. The current workstation's Python SQLite 3.49.1 is only an environment observation; it is NOT the selected VFS source pin. Before implementation, freeze the exact amalgamation/sourceid/header hashes and compile options required by r3. The first prototype target is Windows x64 only. x86 and ARM64 are unsupported until separately reviewed and tested.

The lock-slot byte positions below follow SQLite's WAL-index format and must be checked against the exact pinned `wal.c` source/build. The implementation must not silently carry these values across a source change that alters the WAL-index layout.

## 2. WAL lock-slot layout

SQLite reserves eight consecutive lock bytes in the WAL-index shared-memory object. For the pinned WAL format, the expected base is byte offset 120 and the expected range is 120..127 inclusive. The build/review gate must verify that the pinned source's `WALINDEX_LOCK_OFFSET` expression evaluates to 120 and `SQLITE_SHM_NLOCK` equals 8.

| xShmLock offset | SHM file byte | SQLite role | Permitted lock mode |
|---:|---:|---|---|
| 0 | 120 | `WAL_WRITE_LOCK` | EXCLUSIVE only |
| 1 | 121 | `WAL_CKPT_LOCK` | EXCLUSIVE only |
| 2 | 122 | `WAL_RECOVER_LOCK` | EXCLUSIVE only |
| 3 | 123 | `WAL_READ_LOCK(0)` | SHARED or EXCLUSIVE |
| 4 | 124 | `WAL_READ_LOCK(1)` | SHARED or EXCLUSIVE |
| 5 | 125 | `WAL_READ_LOCK(2)` | SHARED or EXCLUSIVE |
| 6 | 126 | `WAL_READ_LOCK(3)` | SHARED or EXCLUSIVE |
| 7 | 127 | `WAL_READ_LOCK(4)` | SHARED or EXCLUSIVE |

The eight bytes are reserved for locking and must never be used as ordinary WAL-index payload. The `xShmLock` `offset` is a zero-based lock-slot index, not a byte offset in the SHM file. The native byte offset is `verified_WALINDEX_LOCK_OFFSET + offset`.

## 3. Exact xShmLock input contract

The only accepted flag combinations are the four SQLite-defined combinations:

| Operation | Exact flags | Meaning |
|---|---:|---|
| Acquire shared | `SQLITE_SHM_LOCK | SQLITE_SHM_SHARED` | Acquire shared ownership |
| Acquire exclusive | `SQLITE_SHM_LOCK | SQLITE_SHM_EXCLUSIVE` | Acquire exclusive ownership |
| Release shared | `SQLITE_SHM_UNLOCK | SQLITE_SHM_SHARED` | Release a previously acquired shared lock |
| Release exclusive | `SQLITE_SHM_UNLOCK | SQLITE_SHM_EXCLUSIVE` | Release a previously acquired exclusive lock |

Reject every other bit pattern, including LOCK+UNLOCK, SHARED+EXCLUSIVE, zero, unknown bits, or a flag value that is merely a superset of a legal combination.

Argument validation is exact:

- `offset` must be an integer in `[0, 7]`; bool is not an integer for this contract.
- `n` must be an integer in `[1, 8]`; bool is rejected.
- `offset + n` must be `<= 8`; integer overflow is checked before addition in native code.
- **SQLite Windows VFS call constraint:** if `flags` contains `SQLITE_SHM_SHARED`, then `n` MUST equal exactly `1` for both LOCK and UNLOCK. A SHARED request with `n > 1` is rejected. If `n > 1`, `flags` MUST contain `SQLITE_SHM_EXCLUSIVE`; multi-slot ranges are EXCLUSIVE-only. This follows the upstream Windows VFS `winShmLock` contract (`n==1 || exclusive`) and its shared-unlock assertion; the exact pinned source must be checked before implementation.
- The requested range is the contiguous set `[offset, offset+n)`. For an EXCLUSIVE multi-slot acquisition, the Windows lock request must cover the complete range in one operation; do not loop over individual bytes and expose partial acquisition. SHARED always addresses exactly one slot.
- Ownership is recorded as per-connection per-slot masks, not as a requirement to reproduce the original API call's exact `(offset,n)` tuple. An UNLOCK request is valid when every slot in its requested range is currently owned by that same SQLite connection in the same SHARED or EXCLUSIVE mode. A valid subset of a previously acquired EXCLUSIVE range may be released; unowned slots or mode mismatch reject the entire unlock before changing any state. The implementation must map the subset to the exact corresponding native byte range(s) and prove that partial-range `UnlockFileEx` behavior is supported by the selected Windows/filesystem combination; if not, it must retain the larger lock until all slots in that kernel range can be released together, without falsely clearing per-slot ownership.
- Repeated SHARED LOCK by the same connection for a slot it already holds SHARED is an idempotent/no-op acquisition at the VFS ownership layer: do not issue a second kernel acquisition or increment the local shared-holder count twice. Repeated EXCLUSIVE acquisition by the same connection for any already-held slot is rejected. The upstream Windows VFS asserts that the requested EXCLUSIVE mask does not overlap that connection's existing `exclMask`; the pinned source must be checked for the exact release, but the first prototype must preserve this strict rule rather than treating EXCLUSIVE acquisition as idempotent. A connection cannot use a repeated request to upgrade SHARED to EXCLUSIVE.
- Unlocking a shared slot as exclusive (or vice versa), unlocking an unowned slot, unlocking a slot owned by another connection, or changing directly between SHARED and EXCLUSIVE is rejected as a contract violation. An unlock range must be validated in full before any slot or kernel state changes.
- Per connection and per slot, the legal state transitions are UNLOCKED→SHARED, UNLOCKED→EXCLUSIVE, SHARED→UNLOCKED, and EXCLUSIVE→UNLOCKED. A SHARED↔EXCLUSIVE conversion must first unlock and then acquire separately. Repeated SHARED→SHARED by the same connection is the idempotent case above.

The first implementation must also validate the pinned SQLite source's actual call patterns. The role table above is a protocol description, not permission to invent lock combinations that SQLite itself does not request.

## 4. Windows cross-process lock primitive

### 4.1 Candidate primitive

The initial Windows x64 candidate is `LockFileEx` / `UnlockFileEx` on the retained `-shm` file handle. Upstream SQLite's Windows VFS source (`src/os_win.c`) also uses these APIs in its locking backend, which supports the choice as a candidate; it does not prove that a custom handle-relative VFS is correct, and no upstream path-opening code is adopted as a security boundary. This remains a design choice pending prototype evidence, not an implementation claim.

For one request:

- `OVERLAPPED.Offset = verified_WALINDEX_LOCK_OFFSET + offset` and `OffsetHigh = 0`.
- `nNumberOfBytesToLockLow = n`, `nNumberOfBytesToLockHigh = 0`, `dwReserved = 0`.
- SHARED maps to `dwFlags = LOCKFILE_FAIL_IMMEDIATELY` (no `LOCKFILE_EXCLUSIVE_LOCK`).
- EXCLUSIVE maps to `dwFlags = LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY`.
- The file handle must use the synchronous I/O mode selected by the prototype; `LOCKFILE_FAIL_IMMEDIATELY` is mandatory so lock contention cannot leave an untracked pending asynchronous request.
- `UnlockFileEx` must use the same canonical SHM file handle used for the successful acquisition. The unlock byte offset and length identify the exact subrange being released; they are not required to equal the original acquisition offset and full range length. The requested subrange must be wholly contained in the lock coverage still owned by this VFS node and connection. Whether Windows permits the required partial-range unlock on the selected handle/filesystem is an implementation gate, not an assumption.
- The `OVERLAPPED` storage must remain valid for the duration required by the API call. The event member may be NULL only where the selected synchronous-handle contract permits it.

A conflicting lock is expected to surface as `ERROR_LOCK_VIOLATION` and is the only condition that may be translated to `SQLITE_BUSY`; the exact `GetLastError()` value must still be verified on every pinned Windows build/filesystem. `ERROR_IO_PENDING` is unexpected for the selected synchronous handle plus `LOCKFILE_FAIL_IMMEDIATELY` contract and must fail closed, not be treated as an acquired lock. Any unexpected error, pending operation, invalid handle, identity mismatch, or unlock failure maps to an I/O failure and a Guardian fail-closed path; it must not be reported as successful acquisition/release.

### 4.2 Process-local coordination is mandatory

Windows byte-range locks are not a substitute for SQLite's in-process coordination. The VFS must maintain one process-local SHM node per verified `(VolumeSerialNumber, FileId)` identity, with:

- one canonical retained SHM lock handle per process/node;
- a process-local mutex protecting the lock table and connection ownership records;
- per-slot state recording the local connection owners and SHARED/EXCLUSIVE mode, represented as per-connection shared/exclusive ownership masks consistent with SQLite Windows VFS call semantics;
- reference counting for compatible local SHARED holders;
- exclusion of any local SHARED holder when granting local EXCLUSIVE ownership;
- exact per-slot ownership bookkeeping so one connection cannot unlock another connection's lock; unlock validates the full requested slot subset and mode atomically before issuing any native unlock;
- a single kernel LockFileEx acquisition for the first local holder and a single UnlockFileEx after the last local holder releases, where that aggregation is compatible with the pinned SQLite call protocol.

A local EXCLUSIVE request is allowed only when no other local connection owns any slot in the requested range. A local SHARED request (always one slot) is allowed only when no local EXCLUSIVE owner exists. A repeated SHARED request by the same connection for a slot already in its shared mask is a no-op and must not create another local or kernel holder. The local table is reserved under its mutex before the kernel operation and committed only after the kernel operation succeeds. If the kernel acquisition fails, all provisional local state is rolled back before returning. If rollback or kernel unlock fails, preserve ownership state, mark the SHM node unusable, and raise a fatal VFS/Guardian fence; never clear bookkeeping while the OS lock may still exist.

All connections in one process must use the same canonical lock handle for the SHM node. Do not open a second handle and assume Windows will treat same-process overlapping locks as independent connection locks. The exact same-process semantics and the selected sharing design must be verified by tests against the pinned Windows build.

### 4.3 Memory-mapped view limitation

Microsoft documents that byte-range locks do not prevent reads or writes through a memory-mapped file view. This design uses LockFileEx only as an inter-process lock-arbitration primitive: SQLite's eight WAL lock bytes are reserved and are not ordinary payload. The implementation must not claim that LockFileEx protects mapped WAL-index data from direct reads/writes. Shared-memory data ordering is handled separately by `xShmBarrier`, and data access remains governed by SQLite's WAL protocol.

If the selected filesystem or Windows build does not provide the required cross-process lock conflict behavior for the retained SHM handle, WAL mode is unsupported on that combination and the Guardian Ledger must refuse to open in WAL mode. No no-lock or path-based fallback is allowed.

## 5. xShmBarrier exact memory-ordering contract

For the first Windows x64 prototype, `xShmBarrier` must call the Windows SDK `MemoryBarrier()` macro from `winnt.h` (through the pinned SDK/compiler build). The selected target must compile and verify the emitted x64 fence implementation. A compiler-only barrier such as `_ReadBarrier`, `_WriteBarrier` or `_ReadWriteBarrier` is not sufficient and must not be substituted.

The contract is a full memory-ordering fence between shared WAL-index memory accesses before and after the call: no CPU read/write operation may be reordered across the barrier, and compiler ordering must be verified for the pinned compiler/SDK combination. Preserve the volatile/shared-memory access semantics used by the pinned SQLite WAL implementation; do not replace the barrier with a no-op because x86/x64 is commonly strongly ordered.

`MemoryBarrier()` is not a lock, does not make non-atomic data races safe, does not replace `xShmLock`, does not flush mapped pages to stable storage, and does not replace `xSync`/`FlushFileBuffers` durability. It only supplies the memory-ordering fence required by the shared-memory protocol.

The first prototype supports Windows x64 only. Any ARM64/x86 build requires a separate compiler/SDK review, generated-code inspection, and cross-process memory-order litmus tests before it can be enabled.

## 6. Required deterministic test matrix

### xShmLock contract tests

1. Exhaustively test all 16 combinations of the four defined flag bits and reject every value except the four legal combinations.
2. Test `offset` values -1, 0, 7, 8; `n` values -1, 0, 1, 2, 8, 9; and every boundary where `offset+n` is 8 or exceeds 8. Reject bool and integer-overflow cases. For both SHARED LOCK and SHARED UNLOCK, prove `n==1` is required and `n>1` is rejected; for EXCLUSIVE, test legal multi-slot ranges and end-boundary cases.
3. Test every lock slot 0..7 and verify native byte offsets 120..127 against the pinned source-derived base.
4. Test contiguous multi-byte ranges, including full 0..7 range, and prove one kernel request either acquires the entire range or returns contention; no partial ownership may remain.
5. Test all four acquire/release combinations, mismatched unlock mode, double unlock, unlock by a different connection, SHARED→EXCLUSIVE without unlock, and EXCLUSIVE→SHARED without unlock. Test a valid subset unlock of a multi-slot EXCLUSIVE ownership mask; reject a range containing even one unowned slot without partial unlock. Test repeated SHARED acquisition by the same connection is a no-op with no duplicate kernel call or refcount increment.
6. Test multiple local connections sharing the same slot, local shared/exclusive conflicts, first/last holder kernel lock transitions, and one canonical handle per process/node.
7. Test 2+ processes contending on every slot and multi-slot range; prove SHARED/SHARED compatibility, SHARED/EXCLUSIVE conflict, EXCLUSIVE/SHARED conflict, EXCLUSIVE/EXCLUSIVE conflict, and correct release after process termination.
8. Inject LockFileEx and UnlockFileEx errors, unexpected `GetLastError`, invalid handle, and cleanup failures. Only verified contention returns SQLITE_BUSY; all uncertain ownership states fence and retain conservative bookkeeping.
9. Confirm no code relies on byte-range locks to block memory-mapped reads/writes; test the lock arbitration separately from mapped data visibility.

### xShmBarrier tests

1. Compile with the pinned Windows SDK/compiler and inspect generated x64 code to confirm the `MemoryBarrier()` implementation is a full hardware fence, not a compiler-only no-op.
2. Run producer/consumer cross-process litmus tests over the actual mapped `-shm` view: publish data then sequence/marker; consumer observes marker then data; repeat at high iteration counts under CPU load.
3. Run both write→read and read→write ordering cases required by the pinned SQLite WAL call sites.
4. Verify xShmBarrier does not alter lock ownership, does not call disk flush APIs, and is not used as a replacement for xShmLock/xSync.
5. Repeat on every supported Windows build and filesystem. Unsupported combinations fail closed.

### Source and platform conformance

- Pin and record the exact SQLite `wal.c` source hash and verify `SQLITE_SHM_NLOCK=8` and WAL lock base 120 for that source.
- Run WAL recovery, checkpoint, stale `-shm`, crash/reopen, multi-connection and multi-process tests using the exact VFS and exact SQLite binary.
- Verify Windows lock behavior on the retained SHM handle and actual filesystem; do not infer it from API signatures alone.
- Record OS build, filesystem type, compiler/SDK versions, source hashes, exact GetLastError values and test artifacts.

## 7. Updated go/no-go gates

No implementation may be called complete until all r3 gates and all r4 tests pass. In particular:

1. The source-derived 8-slot layout and base offset are verified against the pinned SQLite source.
2. All xShmLock inputs are validated exactly; SHARED lock/unlock require n==1; multi-slot ranges are EXCLUSIVE-only; per-slot mask ownership, idempotent repeated SHARED acquisition and valid subset unlock are proven.
3. Windows kernel locks and process-local coordination work together across threads and processes, with no second-handle ownership ambiguity.
4. `xShmBarrier` uses the pinned SDK `MemoryBarrier()` implementation and passes generated-code and cross-process visibility tests.
5. The VFS retains correct SQLite WAL crash/recovery and shared-memory lifecycle semantics.
6. The actual SQLite `xOpen` handles and all sidecars remain bound to the trusted parent-directory handle policy in r3.

## 8. Current status after r4 design addendum

- r3's unspecified xShmLock layout/flags and xShmBarrier primitive are specified; r5 additionally records the SQLite Windows VFS SHARED n==1 constraint, EXCLUSIVE-only multi-slot ranges, per-slot mask ownership, valid subset unlock semantics and repeated-SHARED no-op behavior.
- This is a specification-level change only. No C/C++ compiler, Windows SDK, SQLite amalgamation or custom VFS is currently available on the workstation; no prototype or runtime lock/barrier test was performed.
- Exact SQLite release/sourceid/header hashes and compile options remain OPEN P1.
- Parent-directory handle-relative open and reparse resistance remain OPEN P1.
- Raw external SQLite writes, database snapshot rollback, dedicated Guardian service SID/NTFS ACL, TPM monotonic anchoring and real Guardian/IPC integration remain OPEN.
- H2-C remains FAIL / OPEN and must not be production-enabled.

## 9. References

- SQLite WAL-mode file format and lock slots: https://www.sqlite.org/walformat.html
- SQLite `xShmLock` legal flags: https://www.sqlite.org/c3ref/c_shm_exclusive.html
- SQLite maximum `xShmLock` index: https://www.sqlite.org/c3ref/c_shm_nlock.html
- SQLite `sqlite3_io_methods` interface versions: https://www.sqlite.org/c3ref/io_methods.html
- SQLite WAL implementation source (must be pinned to a release before implementation): https://github.com/sqlite/sqlite/blob/master/src/wal.c
- SQLite Windows VFS locking implementation for comparison only (must be pinned to a release before implementation): https://github.com/sqlite/sqlite/blob/master/src/os_win.c
- Microsoft `LockFileEx`: https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-lockfileex
- Microsoft byte-range lock and memory-mapped-file limitation: https://learn.microsoft.com/en-us/windows/win32/fileio/locking-and-unlocking-byte-ranges-in-files
- Microsoft `UnlockFileEx`: https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-unlockfileex
- Microsoft `MemoryBarrier`: https://learn.microsoft.com/en-us/windows/win32/api/winnt/nf-winnt-memorybarrier




## 10. r5 audit-driven change record

The independent r4 review identified that the r4 wording allowed multi-slot SHARED requests. SQLite's upstream Windows VFS `winShmLock` contract requires `n==1 || exclusive`, and its shared-unlock path likewise requires a single slot. The r5 rules above therefore require `n==1` for both SHARED LOCK and SHARED UNLOCK, and permit `n>1` only for EXCLUSIVE operations.

The review also clarified that SQLite Windows VFS ownership is mask/slot based. r5 therefore validates each slot in the requested unlock range against the same connection's held mode, allows a valid subset of an EXCLUSIVE range to be released, and specifies repeated same-connection SHARED acquisition as a no-op rather than a second kernel acquisition/refcount increment. Native partial-range UnlockFileEx behavior remains a prototype verification gate; if unsupported, the implementation must conservatively retain the encompassing native lock rather than lie about released ownership.

This change closes the r4 specification omission only. It does not implement a VFS or prove Windows native locking behavior. The exact upstream source must be pinned and rechecked before coding.

### r5 source cross-check refinement

The upstream SQLite Windows VFS `winShmLock` implementation confirms the `n==1 || exclusive` assertion, the SHARED unlock `n==1` assertion, per-connection `sharedMask`/`exclMask` validation, and the rule that an EXCLUSIVE request must not overlap the same connection's existing `exclMask`. r5 therefore explicitly rejects repeated EXCLUSIVE acquisition on already-held slots; only repeated SHARED acquisition is a no-op. The source remains an upstream comparison, not the pinned implementation source. Pin and recheck the exact SQLite release before coding.

## 11. r6 clarification — partial-range UnlockFileEx contract

The same-handle requirement in section 4.1 is an object-identity requirement: acquire and unlock operate on the same retained canonical `-shm` handle. It does **not** require the unlock request to repeat the original acquisition's complete byte range. For a valid subset release, the native unlock range is the exact byte subrange corresponding to the requested EXCLUSIVE slot subset, and it must be contained in the still-owned native lock coverage.

This wording does not claim that partial-range `UnlockFileEx` is supported on every Windows build or filesystem. Before enabling subset release, the Native prototype must demonstrate, on the pinned Windows build and filesystem, that unlocking a strict subrange releases only that subrange, preserves the remaining lock coverage, and reports reliable errors. Tests must include adjacent and non-adjacent subsets, repeated/overlapping unlock attempts, contention from a second process on both released and retained bytes, and failure injection. The same canonical handle must be used throughout; opening another handle to perform the unlock is forbidden.

If the selected platform cannot prove these semantics, the VFS must not clear the requested slots' ownership masks or return SQLITE_OK for the subset unlock. It must retain the complete native lock and conservative ownership state, mark the SHM node unusable, and take the Guardian fail-closed path. It must not pretend that a logical subset was released while the kernel still protects the encompassing range. A later safe recovery may release the entire native range only after all corresponding SQLite ownership has been reconciled.

This r6 clarification resolves the contradictory wording only. It does not establish Native API behavior, does not change production code, and does not close the Windows/filesystem verification gate. H2-C remains FAIL / OPEN.