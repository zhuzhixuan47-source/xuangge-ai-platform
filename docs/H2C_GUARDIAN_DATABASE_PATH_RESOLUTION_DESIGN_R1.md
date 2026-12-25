# H2-C Guardian Authorization Database Path Resolution Design r1

Status: DESIGN ONLY ? no production path-resolution implementation is claimed.
Date: 2026-12-20

## 1. Problem and threat model

`_WindowsDatabasePathPin` currently calls `Path.resolve()` and then opens the resulting string with `CreateFileW`. The retained file handle denies DELETE sharing for the final database file, but it does not atomically bind the ancestor directory chain used during pathname resolution. A parent directory junction/symlink/reparse point can potentially be changed between canonicalization and open, or an ancestor can redirect resolution to a different target. `FILE_FLAG_OPEN_REPARSE_POINT` on the final file alone is insufficient because it does not pin every ancestor component.

The security goal is that the database opened by SQLite is the same file object reached through a verified, stable directory chain, and that no untrusted principal can redirect that chain during acquisition or while the ledger is active. The design must fail closed on unsupported filesystem/provider behavior.

Out of scope for this item: raw SQLite writes by a principal that already has write access, whole-database rollback, TPM monotonic anchoring, and Guardian service identity/ACL deployment. Those remain separate P1 production blockers.

## 2. Required invariants

1. Resolve the configured database path to an explicit trusted root and relative component list; reject device paths, UNC paths unless explicitly supported, alternate data streams, `.`/`..`, empty components, and unexpected volume transitions.
2. Open and retain a handle to the trusted root directory. Verify it is a directory, is not itself a reparse point, and resides on an allowed local volume/filesystem.
3. Walk each directory component without returning to ambient string-path resolution. Each opened component must be relative to the already-held parent directory handle, opened with reparse-point inspection semantics, and checked for directory type, reparse attributes/tag, volume identity, and stable file identity.
4. Reject every reparse point in the path chain by default. Any future allowlist for a specific reparse tag requires an explicit reviewed policy and target identity binding; no transparent traversal is permitted.
5. Create/open the final database relative to the verified parent directory handle with no DELETE sharing. Keep the final file handle and all directory handles needed to preserve the chain for the entire Ledger lifetime.
6. SQLite must open the exact file object represented by the retained final handle. A string path reopened independently is not sufficient proof. The implementation must provide a reviewed Windows mechanism to hand SQLite the same file object or verify identity before and after SQLite open while the directory chain remains pinned and protected.
7. On any mismatch, reparse tag, identity change, unsupported API, access-denied ambiguity, or uncertain result, fail closed before schema reads/writes. Do not silently fall back to `Path.resolve()` plus ordinary `sqlite3.connect(path)`.
8. Close is serialized with all Ledger operations. Directory and file handles are released in reverse acquisition order only after SQLite connections are closed. Every `CloseHandle` result is checked; failed close retains the handle state and reports an error.

## 3. Windows API strategy candidates

### Candidate A ? handle-relative native open

Use a small, separately reviewed native layer around `NtCreateFile` with `OBJECT_ATTRIBUTES.RootDirectory` to open one path component relative to a previously opened directory handle. Open directory components with `FILE_OPEN_REPARSE_POINT` and directory options, then query `FileAttributeTagInfo`, `FileIdInfo`, and volume identity before proceeding. This is the only candidate that directly avoids re-resolving each child from the process current namespace.

Risks/requirements:
- `NtCreateFile`/`NtQueryInformationFile` are Native API surfaces; ABI declarations, status conversion, structure packing, supported Windows versions, and filesystem behavior require dedicated review and tests.
- Must not follow a reparse point accidentally. If a component is a reparse point, reject it; do not ask the kernel to traverse it.
- Validate directory handles and file IDs, not path strings.
- No production implementation until the exact Native API contract and SQLite same-file-object handoff are proven.

### Candidate B ? protected directory tree plus Win32 handle verification

Require the configured root and all ancestors to be owned by the Guardian service identity / trusted administrators and not writable by Gateway, Worker, or ordinary users. Open each component with Win32 directory handles, inspect reparse attributes and file IDs, verify the canonical final path and volume, and retain handles. This can be a defensible deployment control only if ACLs make ancestor replacement impossible to the threat actors in scope.

Limitations:
- It does not by itself provide atomic handle-relative traversal when a same-account or privileged actor can mutate ancestor entries.
- A pre/post check around ordinary `CreateFileW(full_path)` is not a complete race proof if an attacker can change the namespace between checks.
- Must be rejected as a complete solution where untrusted principals can modify any ancestor directory.

## 4. Recommended staged approach

1. Keep current Path Pin implementation fail-closed and mark ancestor-path integrity OPEN; do not represent `Path.resolve()` or final-file no-delete sharing as closing this issue.
2. First define the production directory ownership/ACL model for a dedicated Guardian service SID, including database parent, ancestor directories, DB, WAL, SHM, and backup/recovery paths. This requires a real Guardian service identity and is not to be applied to the developer workstation in this design task.
3. Prototype Candidate A in an isolated TEMP-only Windows test package. Do not connect it to the live Ledger or alter system ACLs.
4. Prove a same-file-object SQLite handoff. If this cannot be achieved with supported and reviewed APIs, explicitly narrow the accepted threat model to ACL-protected immutable ancestors and document that same-account/administrator tampering is out of scope; do not claim reparse-race resistance.
5. Add deterministic junction/symlink swap tests at every ancestor boundary, including swaps before/during/after component open, final file replacement attempts, volume changes, unsupported filesystems, and close failures.
6. Only after independent audit should the selected strategy replace the current path acquisition logic.

## 5. Required test matrix

- Normal trusted local directory path succeeds.
- Reparse point at root, each intermediate directory, and final file is rejected.
- Deterministic parent junction swap between each path-resolution/open boundary cannot redirect the final file.
- Directory/file identity and volume mismatch fail closed.
- Concurrent open/close and multiple Ledger instances preserve handle ownership and no-delete sharing.
- SQLite is proven to address the same file identity as the pinned final handle.
- DB/WAL/SHM sidecar behavior is explicitly tested; pinning only the main DB does not silently imply sidecars are protected.
- All native handles close in reverse order; injected close failure preserves retryable handle state.
- Full offline suite and independent TEMP extraction remain mandatory.

## 6. Current status and prohibitions

- Current implementation remains `Path.resolve()` followed by `CreateFileW(full_path)`; ancestor reparse-point race is NOT fixed.
- No real Guardian service SID or NTFS ACL has been provisioned.
- No SCM service, Named Pipe, TPM NV access, CNG key provider, or production Dispatcher has been enabled.
- Do not change Windows ACLs, reparse points, firewall, ports, services, or system configuration as part of this design.
- Do not weaken the existing Path Pin or fall back on non-Windows.
- Raw external SQLite writes and whole-database rollback remain independent P1 blockers.
