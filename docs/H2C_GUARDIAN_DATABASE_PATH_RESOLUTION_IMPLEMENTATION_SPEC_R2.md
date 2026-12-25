# H2-C Guardian Authorization Database Path Resolution ? Implementation Specification r2

Status: DESIGN ONLY. No production path code is changed by this specification. H2-C remains FAIL / OPEN.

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

A. **Custom SQLite VFS (preferred for strongest proof):** implement/register a Guardian-specific VFS whose `xOpen` opens the main database and all sidecars relative to retained directory handles using the safe component opener. `xOpen` obtains `FILE_ID_INFO` from the exact handle stored in `sqlite3_file` and compares it with the expected pinned identity before returning success. The VFS must correctly implement SQLite's complete `sqlite3_io_methods`, including read/write/truncate/sync/size/lock/unlock/check-reserved-lock/file-control/sector-size/device-characteristics/close, plus VFS `xDelete`, `xAccess`, `xFullPathname`, randomness, sleep, time and dynamic-loading policy. Do not disable locking. A C/C++ VFS is likely required; a Python `sqlite3` wrapper alone is not sufficient.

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
