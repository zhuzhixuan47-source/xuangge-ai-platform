# H2-C Guardian Authorization Database Path Resolution — WAL Lock / Barrier Specification r4

Status: DESIGN ADDENDUM ONLY. Read together with `H2C_GUARDIAN_DATABASE_PATH_RESOLUTION_IMPLEMENTATION_SPEC_R3.md`. This document supersedes r3 section 4.4.3 and its unresolved xShmLock/xShmBarrier items only. No production code, Native API, SQLite VFS, ACL, TPM state or Windows configuration is changed. H2-C remains FAIL / OPEN.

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
- The requested range is the contiguous set `[offset, offset+n)`. The Windows lock request must cover that complete range in one operation; do not loop over individual bytes and expose partial acquisition.
- Unlock must match a range and mode previously acquired by the same SQLite connection. Unlocking a shared acquisition as exclusive (or vice versa), unlocking an unowned slot, or changing directly between SHARED and EXCLUSIVE is rejected as a contract violation.
- The only legal state transition for a given connection/slot is UNLOCKED→SHARED, UNLOCKED→EXCLUSIVE, SHARED→UNLOCKED, or EXCLUSIVE→UNLOCKED. A SHARED↔EXCLUSIVE conversion must first unlock and then acquire separately.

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
- `UnlockFileEx` must use the exact same handle, byte offset and range length as the successful acquisition.
- The `OVERLAPPED` storage must remain valid for the duration required by the API call. The event member may be NULL only where the selected synchronous-handle contract permits it.

A conflicting lock is expected to surface as `ERROR_LOCK_VIOLATION` and is the only condition that may be translated to `SQLITE_BUSY`; the exact `GetLastError()` value must still be verified on every pinned Windows build/filesystem. `ERROR_IO_PENDING` is unexpected for the selected synchronous handle plus `LOCKFILE_FAIL_IMMEDIATELY` contract and must fail closed, not be treated as an acquired lock. Any unexpected error, pending operation, invalid handle, identity mismatch, or unlock failure maps to an I/O failure and a Guardian fail-closed path; it must not be reported as successful acquisition/release.

### 4.2 Process-local coordination is mandatory

Windows byte-range locks are not a substitute for SQLite's in-process coordination. The VFS must maintain one process-local SHM node per verified `(VolumeSerialNumber, FileId)` identity, with:

- one canonical retained SHM lock handle per process/node;
- a process-local mutex protecting the lock table and connection ownership records;
- per-slot state recording the local connection owners and SHARED/EXCLUSIVE mode;
- reference counting for compatible local SHARED holders;
- exclusion of any local SHARED holder when granting local EXCLUSIVE ownership;
- exact ownership bookkeeping so one connection cannot unlock another connection's lock;
- a single kernel LockFileEx acquisition for the first local holder and a single UnlockFileEx after the last local holder releases, where that aggregation is compatible with the pinned SQLite call protocol.

A local EXCLUSIVE request is allowed only when no other local connection owns that slot. A local SHARED request is allowed only when no local EXCLUSIVE owner exists. The local table is reserved under its mutex before the kernel operation and committed only after the kernel operation succeeds. If the kernel acquisition fails, all provisional local state is rolled back before returning. If rollback or kernel unlock fails, preserve ownership state, mark the SHM node unusable, and raise a fatal VFS/Guardian fence; never clear bookkeeping while the OS lock may still exist.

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
2. Test `offset` values -1, 0, 7, 8; `n` values -1, 0, 1, 8, 9; and every boundary where `offset+n` is 8 or exceeds 8. Reject bool and integer-overflow cases.
3. Test every lock slot 0..7 and verify native byte offsets 120..127 against the pinned source-derived base.
4. Test contiguous multi-byte ranges, including full 0..7 range, and prove one kernel request either acquires the entire range or returns contention; no partial ownership may remain.
5. Test all four acquire/release combinations, mismatched unlock mode, double unlock, unlock by a different connection, SHARED→EXCLUSIVE without unlock, and EXCLUSIVE→SHARED without unlock.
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
2. All xShmLock inputs are validated exactly; all-or-none range acquisition and per-connection ownership are proven.
3. Windows kernel locks and process-local coordination work together across threads and processes, with no second-handle ownership ambiguity.
4. `xShmBarrier` uses the pinned SDK `MemoryBarrier()` implementation and passes generated-code and cross-process visibility tests.
5. The VFS retains correct SQLite WAL crash/recovery and shared-memory lifecycle semantics.
6. The actual SQLite `xOpen` handles and all sidecars remain bound to the trusted parent-directory handle policy in r3.

## 8. Current status after r4 design addendum

- r3's unspecified xShmLock layout/flags and xShmBarrier primitive are now specified as a concrete, testable Windows x64 candidate contract.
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
- SQLite Windows VFS locking implementation for comparison only: https://github.com/sqlite/sqlite/blob/master/src/os_win.c
- Microsoft `LockFileEx`: https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-lockfileex
- Microsoft byte-range lock and memory-mapped-file limitation: https://learn.microsoft.com/en-us/windows/win32/fileio/locking-and-unlocking-byte-ranges-in-files
- Microsoft `UnlockFileEx`: https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-unlockfileex
- Microsoft `MemoryBarrier`: https://learn.microsoft.com/en-us/windows/win32/api/winnt/nf-winnt-memorybarrier



