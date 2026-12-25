# H2-C Guardian Authorization Database Path Resolution ? Implementation Specification r3

Status: DESIGN ONLY. This r3 supersedes r2 for future VFS implementation planning. No production path code is changed. H2-C remains FAIL / OPEN.

## 1. Scope and threat model

The existing `_WindowsDatabasePathPin` resolves a path and then calls `CreateFileW` on the resulting string. Its retained final-file handle blocks ordinary rename/replace/delete while that handle remains open, but it does not atomically bind the ancestor directory chain used during pathname resolution. A parent directory junction/reparse substitution remains an OPEN P1.

The target security property is narrower and testable: starting from a trusted, already-open Guardian data-root directory handle, every path component is opened relative to the preceding directory handle; no reparse point is followed; every opened object is checked as the expected object type; the database and SQLite's actual main-file handle are proven to identify the same file object. All failures and unsupported filesystems fail closed.

This does not defend against a malicious kernel, filesystem driver, administrator, or arbitrary code executing inside the trusted Guardian process. NTFS ACLs and a dedicated Guardian service SID remain required to prevent untrusted principals from modifying the root or database. A same-account attacker with write access to the parent directory is outside any claim that relies only on ordinary ACLs.

## 2. Documented API facts and limits

- `OBJECT_ATTRIBUTES.RootDirectory` allows `ObjectName` to be interpreted relative to an already-open directory handle. This is the basis for component-by-component traversal rather than repeated full-path lookup.
- Microsoft documents `OBJ_DONT_REPARSE` as preventing reparse-point traversal during name parsing and returning `STATUS_REPARSE_POINT_ENCOUNTERED` when a reparse point is encountered. It must be applied to each component open; the implementation must still inspect the returned handle's type and identity.
- Microsoft documents `NtCreateFile` in `winternl.h`, including its `RootDirectory`, `UNICODE_STRING`, `OBJECT_ATTRIBUTES`, `IO_STATUS_BLOCK`, access/share/disposition/options arguments and NTSTATUS return. It is a low-level Native API, not a promise that a Python ctypes declaration is ABI-safe across architectures or Windows releases.
- `FILE_ID_INFO` returned by `GetFileInformationByHandleEx(FileIdInfo)` provides a volume serial number and 128-bit file ID; comparing both values is the documented way to determine whether two open handles refer to the same file on one computer.
- SQLite's VFS is the OS boundary. A VFS `xOpen` creates the `sqlite3_file` object and `sqlite3_io_methods` implement I/O, locking, sync and close. A normal `sqlite3.connect(path)` does not expose its internal Win32 database handle to this Python code, so comparing a separately pinned handle to a path string is not proof of same-object use.

## 3. Native ABI specification gate (must pass before prototype)

### 3.1 Preferred implementation boundary

Do not hand-roll an unverified ctypes ABI as the first production implementation. Prototype a small native C/C++ shim compiled against the Windows SDK headers (`winternl.h`, `winbase.h`) or use a maintained FFI that imports the SDK-compatible declarations. The shim owns all Native API structures and handles; Python receives opaque integer handles plus validated metadata. If ctypes is later selected, its declarations must be generated/checked against the same SDK headers and compile-time ABI assertions.

### 3.2 Required structures and checks

The implementation review must record, for x64 and any explicitly supported x86 build:

- `UNICODE_STRING`: `USHORT Length`, `USHORT MaximumLength`, `PWSTR Buffer`; Length is bytes, not characters; ensure UTF-16 buffer lifetime spans the call and reject embedded NUL / malformed component names.
- `OBJECT_ATTRIBUTES`: `ULONG Length`, `HANDLE RootDirectory`, `PUNICODE_STRING ObjectName`, `ULONG Attributes`, `PVOID SecurityDescriptor`, `PVOID SecurityQualityOfService`.
- `IO_STATUS_BLOCK`: status/pointer union followed by pointer-sized `Information`.
- `HANDLE`, `ULONG_PTR`, pointer alignment, structure sizes and every field offset.
- `NTSTATUS` is a signed 32-bit status value. Success is determined using the documented `NT_SUCCESS(status)` semantics, not Python truthiness. Preserve the raw NTSTATUS and IO_STATUS_BLOCK.Information for audit diagnostics; map to Win32 only for presentation using a documented conversion routine.
- Calling convention must match the SDK's `NTAPI` declaration. Do not assume a 32-bit calling convention from x64 behavior.
- Resolve `NtCreateFile` and any other Native API export from the system `ntdll` module; do not hardcode function addresses or copy undocumented syscall numbers.
- Compile-time `sizeof` and `offsetof` assertions must be compared to runtime declarations. Any mismatch, unsupported architecture, missing export, or unexpected status fails closed.

### 3.3 Directory traversal contract

1. Start with a trusted root directory handle obtained from an explicitly configured absolute root. Verify it is a directory and record volume/file identity. The root's parent chain is trusted by deployment policy/ACL; if that cannot be established, reject the root.
2. Split the relative database path into validated single components. Reject empty, `.`, `..`, drive prefixes, separators within a component, alternate data stream syntax, trailing dot/space aliases, device names, and any path form that escapes the configured root.
3. For each directory component, call `NtCreateFile` with `RootDirectory` equal to the previously retained directory handle, a one-component `UNICODE_STRING`, `OBJ_CASE_INSENSITIVE | OBJ_DONT_REPARSE`, `FILE_OPEN`, directory-only options, and the minimum directory access required. Do not set share-delete on handles whose lifetime is part of the path pin. Validate the returned object is a directory, not a volume/device, and record its volume/file ID and reparse attributes/tag. Retain the handles until Ledger close.
4. Open the final database component relative to the retained parent directory handle. Existing database: `FILE_OPEN`; first-time creation: `FILE_CREATE` only after an independent provisioning authorization and only when the parent directory is trusted. Never use overwrite/supersede dispositions. Request read/write data and required attributes, allow only the share modes proven compatible with SQLite, and omit `FILE_SHARE_DELETE` for the retained pin.
5. Reject any status indicating reparse traversal, name ambiguity, device/volume redirection, unsupported filesystem behavior, or unexpected file type. Do not fall back to `Path.resolve()` or `CreateFileW(full_path)`.
6. Obtain `FILE_ID_INFO` from the final handle. Record `(VolumeSerialNumber, FileId)` as the pinned identity.

The `OBJ_DONT_REPARSE` flag is documented in the `OBJECT_ATTRIBUTES` reference, but the exact combination of `NtCreateFile` flags, filesystem behavior and per-component traversal must be verified on each supported Windows build. The implementation must not infer that a single final-component flag protects ancestors.

## 4. SQLite same-file-object requirement

### 4.1 Why the current Python stdlib path is insufficient

The current standard-library `sqlite3.connect(database_path)` opens the database through SQLite's selected VFS. The Python connection API does not expose the Win32 HANDLE used by that VFS. A separately opened pinned handle plus a second SQLite path open leaves a name-resolution gap and cannot prove that both handles refer to the same object.

### 4.2 Candidate implementation paths

A. **Custom SQLite VFS (preferred for strongest proof):** implement/register a Guardian-specific VFS whose `xOpen` opens the main database and all sidecars relative to retained directory handles using the safe component opener. `xOpen` obtains `FILE_ID_INFO` from the exact handle stored in `sqlite3_file` and compares it with the expected pinned identity before returning success. The VFS must implement the explicitly pinned `sqlite3_io_methods` interface version and the explicitly pinned `sqlite3_vfs` interface version defined in ?4.4 below. Do not describe the implementation as ?complete? without naming those versions and every method required by them. Do not disable locking. A C/C++ VFS is likely required; a Python `sqlite3` wrapper alone is not sufficient.

B. **Maintained binding with custom VFS support:** evaluate APSW or another maintained SQLite binding only if its public extension API can provide the same native handle-relative `xOpen` behavior and preserve correct Windows locking/WAL semantics. A wrapper that merely passes a filename to the default `win32` VFS does not satisfy the property.

C. **Not accepted:** `sqlite3.connect(path)` after separately pinning the file; `ATTACH` to a second path; a post-open path stat without access to the exact SQLite handle; or a custom VFS shim that delegates the actual open to the default path-based VFS.

### 4.3 Sidecar files and WAL

The main database is not the only file. The VFS must safely handle `-wal`, `-shm`, rollback journal, temporary database and any other SQLite-created sibling. Each sidecar must be created/opened relative to the same retained parent-directory handle; validate file type and identity, reject reparse points, and apply the Guardian directory ACL. The VFS must implement SQLite's required locking and shared-memory behavior; do not select `win32-none` or any no-lock VFS. Test WAL and rollback-journal modes, crash recovery, concurrent connections and multi-process access. If any sidecar operation cannot satisfy the same path policy, the Ledger must refuse to open in that mode.

## 5. Handle lifecycle and cleanup

- The Ledger owns the root and every traversed directory handle, the main-file pin, and VFS handles. All are closed only after the SQLite connection has closed and in-flight operations have drained under the same lifecycle lock.
- Close every partially opened handle in reverse order on construction failure. If any close fails, preserve the handle in a retryable cleanup registry and surface an error; do not silently drop it.
- Do not use `__del__` as the correctness path. Explicit `close()` is mandatory and must report incomplete cleanup; destructor cleanup remains best-effort only.
- Verify no handle inheritance into child processes. Use non-inheritable handles and test `GetHandleInformation`/spawn behavior.
- Parent directory handles must remain open for the entire database/VFS lifetime, not only during traversal.

## 6. Required test matrix before replacing the current implementation

### ABI and Native API
- x64 ABI `sizeof`/`offsetof` assertions; x86 only if explicitly supported.
- NTSTATUS success/failure mapping, warning/error statuses, and `IO_STATUS_BLOCK.Information` values.
- Missing exports, malformed Unicode, embedded NUL, long component, unsupported filesystem, and injected call failures all fail closed.

### Reparse and path races (isolated TEMP only)
- Reparse point at every ancestor depth and at the final component; no traversal may succeed.
- Deterministic parent-directory rename/junction swap between each component open; held handles must continue to identify the originally opened directory tree.
- Symlink, junction, mount point, volume mount, DFS/network path, device namespace and alternate data stream cases are either explicitly supported with proof or rejected.
- Case folding, Unicode normalization, trailing dot/space, reserved names, hard links and short-name aliases.

### SQLite same-object and sidecars
- Prove `FILE_ID_INFO` from the exact SQLite main-file `xOpen` handle equals the pinned file identity.
- Repeat for `-wal`, `-shm`, journal and temporary files; assert every open is handle-relative and within the trusted directory.
- WAL and rollback-journal crash/reopen recovery; locking and 1-thread/16-thread/8-process contention; no lock bypass.
- Inject identity mismatch after open; SQLite must not receive a usable connection.
- Test rename/replace/delete from another process while Ledger is live; test close ordering and partial-construction cleanup.

### Deployment boundary
- Dedicated Guardian service SID, root directory ownership and NTFS DACL inheritance must be separately deployed and verified. Gateway/Worker identities must not write, rename or delete any ancestor or database/sidecar.
- Administrator compromise remains outside the ordinary service ACL threat model and must be stated, not hidden.
- TPM owner-generation/digest anchoring is a separate control against valid old-database snapshot rollback; file IDs and path pinning do not prevent content rollback or raw in-place writes by a principal with write access.

## 7. Go/no-go criteria

No implementation replaces `_WindowsDatabasePathPin` until all are true:

1. ABI declarations are backed by SDK headers and compile-time assertions.
2. Every path component is opened relative to a retained directory handle with reparse traversal rejected.
3. The actual SQLite main database handle is obtained inside the VFS and matches the pinned volume/file identity.
4. Every SQLite sidecar uses the same safe VFS path and correct locking semantics.
5. Deterministic race and full regression tests pass on each supported Windows build/filesystem.
6. Independent read-only security review confirms no path-based fallback or handle-identity gap.
7. Dedicated service identity/ACL and TPM rollback controls are separately integrated and tested.

Until then, the current path pin remains a partial final-file protection only; ancestor-path integrity, raw external writes, snapshot rollback and production Guardian deployment remain OPEN.

## 8. References

- Microsoft Learn, `NtCreateFile`: https://learn.microsoft.com/en-us/windows/win32/api/winternl/nf-winternl-ntcreatefile
- Microsoft Learn, `OBJECT_ATTRIBUTES` (including `RootDirectory` and `OBJ_DONT_REPARSE`): https://learn.microsoft.com/en-us/windows/win32/api/ntdef/ns-ntdef-_object_attributes
- Microsoft Learn, `FILE_ID_INFO`: https://learn.microsoft.com/en-us/windows/desktop/api/winbase/ns-winbase-file_id_info
- SQLite, The OS Interface or VFS: https://sqlite.org/vfs.html


## 4.4 Pinned SQLite ABI and VFS method contract (r3 audit correction)

### 4.4.1 Source and ABI pin

Before implementation, select and vendor or otherwise immutably pin one SQLite amalgamation release. Record all of:

- `sqlite3_libversion_number()` and `sqlite3_libversion()` expected at runtime;
- `sqlite3_sourceid()` exact source identifier;
- SHA-256 of the exact `sqlite3.h` and amalgamation source used to compile the Guardian VFS;
- compiler, target architecture, compile definitions (especially `SQLITE_THREADSAFE`, `SQLITE_OMIT_LOAD_EXTENSION`, and any VFS-relevant options), and structure-layout assertions;
- `sqlite3_vfs.iVersion` and `sqlite3_io_methods.iVersion` values exposed by the registered VFS and each opened file.

At registration/open, compare runtime SQLite identity to the pinned build. A version/source/header mismatch, unexpected interface version, or ABI assertion failure must prevent Ledger startup. Do not silently run against the system SQLite bundled with an arbitrary Python distribution.

### 4.4.2 Required `sqlite3_io_methods` contract

The initial implementation target is `sqlite3_io_methods.iVersion = 2` (not 3):

- Version 1 methods are mandatory: `xClose`, `xRead`, `xWrite`, `xTruncate`, `xSync`, `xFileSize`, `xLock`, `xUnlock`, `xCheckReservedLock`, `xFileControl`, `xSectorSize`, and `xDeviceCharacteristics`.
- Version 2 methods are mandatory for WAL support: `xShmMap`, `xShmLock`, `xShmBarrier`, and `xShmUnmap`. Each must be implemented with correct cross-process semantics; no stub-success methods and no fallback to a path-based default VFS.
- Version 3 methods `xFetch` and `xUnfetch` are intentionally not advertised in the first implementation. Set `iVersion=2` and do not provide/use memory-mapped fetch methods. If a later release advertises `iVersion=3`, it must implement and test both methods against the pinned SQLite source and its mmap configuration.

The VFS must not set `pMethods` to a partially initialized table. If `xOpen` fails at any stage, it must follow SQLite's `pMethods` cleanup contract exactly; partial native handles and mappings must be closed in reverse order and cleanup failures surfaced to the Guardian fail-closed path.

### 4.4.3 WAL shared-memory and locking contract

The `-shm` object is not an ordinary optional cache file. The VFS must define and test:

- `xShmMap`: create/open the WAL-index shared-memory object relative to the retained database-parent directory handle; reject reparse points; retain the exact file handle and verify its volume/file identity; map requested regions with correct size/alignment and stable lifetime; handle `extend` and allocation races between processes without truncating another live process's mapping.
- `xShmLock`: implement SQLite's exact lock/unlock flag combinations and byte-range semantics across processes. On Windows, the chosen primitive (for example, byte-range locks on a retained file handle plus required process-local coordination) must be justified against SQLite's documented WAL locking protocol. Reject invalid flag combinations and partial lock acquisition; never report success unless the full requested range is held.
- `xShmBarrier`: provide the memory-ordering barrier required between WAL-index shared-memory reads/writes; a compiler-only barrier is insufficient if the target architecture/API requires a process-visible memory barrier.
- `xShmUnmap`: release mappings and shared-memory handles in a process-safe order. `deleteFlag` may trigger deletion only when SQLite's required last-connection/process semantics are satisfied; deletion must be handle-relative, must not follow a reparse point, and must not remove a live mapping used by another process.
- Process crash, abandoned lock, stale `-shm`, database replacement attempt, concurrent WAL readers/writers, and restart/recovery behavior must be explicitly tested. If correct cross-process shared-memory semantics cannot be demonstrated on a supported filesystem, WAL mode is unsupported there and Ledger must refuse to open in WAL mode; it must not quietly downgrade locking.

The VFS must document whether the shared-memory object is backed by a sibling `-shm` file, a Windows file-mapping object, or both, and show how the chosen design preserves SQLite's cross-process visibility and locking semantics. Every filesystem object created for WAL must obey the same trusted-parent, no-reparse, service-ACL and identity checks as the main database.

### 4.4.4 `sqlite3_vfs` interface contract

The initial implementation target is `sqlite3_vfs.iVersion = 2`:

- Version 1 methods must be implemented or deliberately disabled where SQLite permits: `xOpen`, `xDelete`, `xAccess`, `xFullPathname`, `xRandomness`, `xSleep`, `xCurrentTime`, and `xGetLastError` policy. `xOpen`, `xDelete`, and `xAccess` must never escape the retained root or use untrusted full-path opens. `xFullPathname` is canonicalization/reporting only and must not be treated as an authorization or safe-open primitive.
- `xDlOpen`, `xDlError`, `xDlSym`, and `xDlClose` are explicitly disabled (NULL) and SQLite extension loading must remain disabled at compile time/runtime. No dynamic library loading is permitted through this VFS.
- Version 2 `xCurrentTimeInt64` must be implemented consistently with `xCurrentTime`, or the VFS must document and test the permitted NULL behavior for the pinned SQLite build.
- Version 3 methods `xSetSystemCall`, `xGetSystemCall`, and `xNextSystemCall` are not advertised by the initial VFS (`iVersion=2`). If a future VFS advertises version 3, all three must have a reviewed implementation or a documented supported NULL policy under the pinned SQLite contract.

The VFS registration must be explicit and named; the Ledger must request that exact VFS rather than inheriting the process default. Verify `sqlite3_vfs_find()` returns the expected object and `iVersion` before opening the database. Extension loading, ATTACH to arbitrary paths, URI filename overrides, and any pragma or API that can select another VFS/path must be denied by the Ledger's connection policy.

### 4.4.5 Exact WAL and sidecar path lifecycle

For each database connection, enumerate the actual SQLite open/delete/access operations and prove that the VFS routes them through retained directory handles. This includes the main database, `-wal`, `-shm`, rollback journal, super-journal if applicable, temporary database files and any transient files created by the pinned SQLite release.

- `xDelete` must use a handle-relative delete protocol with identity/type/reparse checks; it must not call `DeleteFileW` on a concatenated untrusted path.
- `xAccess` must inspect relative to the retained parent handle and return only the existence/access facts requested by SQLite; it must not follow a reparse point.
- `xOpen` must reject absolute paths, drive/UNC/device prefixes, URI parameters, `..`, alternate data streams, and names outside the allowed database/sidecar/temp naming policy.
- The VFS must record a per-open audit tuple (logical role, safe relative component, volume/file ID, open flags, connection ID) without logging sensitive file contents or full secrets.
- Test WAL checkpoint, truncate, recovery, journal cleanup, simultaneous first-open, process death during WAL write, and reopen after crash. Verify no sidecar can be swapped through a parent rename/reparse race while handles remain retained.

### 4.4.6 `OBJ_DONT_REPARSE` documentation discrepancy

The general Microsoft `OBJECT_ATTRIBUTES` structure reference documents `OBJ_DONT_REPARSE` and its `STATUS_REPARSE_POINT_ENCOUNTERED` behavior. The `NtCreateFile` function reference describes its `Attributes` argument more narrowly and does not provide an equally explicit per-filesystem support guarantee for this flag. Therefore:

- Treat `OBJ_DONT_REPARSE` as a candidate control, not as a universally proven guarantee across every Windows build/filesystem.
- For every supported Windows build and filesystem, provide an executable test matrix showing reparse points at each ancestor depth and at the final component are rejected with the expected NTSTATUS and no traversal.
- Preserve the exact NTSTATUS/IO_STATUS_BLOCK evidence. Any unsupported status, filesystem, or ambiguity fails closed; do not retry using ordinary path-based Win32 opens.
- The trusted root's own ancestor chain must be established by deployment ownership/ACL and handle identity. The component traversal guarantee begins at that trusted root handle; it does not retroactively secure an untrusted root acquisition path.

## 4.5 Go/no-go additions from r3

Before any SQLite VFS prototype is accepted as an implementation candidate:

1. Pin the exact SQLite amalgamation/source ID/header hashes and assert runtime identity.
2. Implement `sqlite3_io_methods.iVersion=2` with all v1 and v2 methods, especially all four `xShm*` methods; do not advertise v3 until both `xFetch` and `xUnfetch` are implemented and tested.
3. Implement `sqlite3_vfs.iVersion=2` with the required VFS methods; keep extension loading disabled and do not advertise v3 system-call hooks.
4. Demonstrate Windows cross-process WAL shared-memory mapping and byte-range lock semantics, including crash/recovery and stale-shm cleanup.
5. Prove main DB and every sidecar use the same retained parent-directory handle policy and that the exact SQLite `xOpen` handle matches the expected file identity.
6. Record the OBJ_DONT_REPARSE documentation discrepancy and real build/filesystem test evidence; unsupported combinations remain fail closed.

## 9. r3 change record

- r3 is a design-only correction in response to independent audit findings. It does not alter `guardian_authorization.py`, the active Path Pin, SQLite runtime behavior, ACLs, TPM state or Windows configuration.
- No Native API, custom SQLite VFS, SCM service, Guardian process, Named Pipe or real TPM operation was invoked or implemented.
- Current ancestor path safety, raw external SQLite writes, database snapshot rollback, dedicated Guardian service SID/NTFS ACL and production integration remain OPEN.
