# H2-C Guardian Named Pipe Server Factory r1

## Scope

Added `src/xg_platform/windows_pipe_server_factory.py` with a typed protected security policy, a fail-closed server factory, and an explicit Windows `CreateNamedPipeW` adapter.

## Fixed creation contract

- Pipe names are simple local names only (ASCII letters, digits, dot, underscore and hyphen; 1..180 chars). Callers cannot supply a path, remote server name, slash, or UNC prefix.
- The factory constructs the canonical local path `\\.\pipe\<name>`.
- Creation is duplex byte-stream, one instance only, `FILE_FLAG_OVERLAPPED`, and `FILE_FLAG_FIRST_PIPE_INSTANCE`. The first-instance flag rejects a pre-existing same-name pipe object instead of silently joining an unknown instance.
- `PIPE_REJECT_REMOTE_CLIENTS` is mandatory in pipe mode. The server does not accept remote clients.
- Buffer sizes are bounded to 4 KiB..1 MiB.
- A typed immutable policy pins a canonical Windows service SID and exact protected SDDL `D:P(A;;GA;;;SY)(A;;GA;;;<service SID>)`; broad principals and altered policy fields are rejected.
- `CreateNamedPipeW` receives an explicit non-inheritable SECURITY_ATTRIBUTES carrying the converted protected security descriptor. The descriptor is LocalFree'd after the creation call. If descriptor cleanup fails after a handle was created, the adapter attempts to close that handle; a failed close retains its numeric handle in a process-local quarantine list.
- A new `PipeHandleOwner` is created immediately for the returned handle. The factory returns it only if `verify_live_security(handle, policy)` returns the exact boolean `True`. A false, exception, missing verifier, or malformed handle fails closed; the factory closes the handle or retains the Owner in quarantine if teardown cannot be confirmed.

## Important verification boundary

SUPERSEDED by r2/r3. The historical r1 implementation required an injected `live_security_verifier`; that design was removed. Current Native adapter behavior is defined by the r2/r3 sections below and the latest implementation.

## Tests

- Factory focused suite: 8/8 PASS.
- Factory + Acceptor + Named Pipe focused suites: 69/69 PASS.
- Python 3.12 compileall `src tests`: PASS.
- Full offline suite result recorded after execution.

Tests use an injected fake API. No real `CreateNamedPipeW`, `ConnectNamedPipe`, client connection, SCM service, ACL modification, TPM access, or production service startup occurred.

## Remaining OPEN items

- Implement and test native `GetSecurityInfo` live DACL + Owner SID parsing for the pipe object; reject NULL/absent/unprotected DACL, inherited/extra ACEs, wrong trustee/mask, and untrusted owner.
- Verify the actual service token contains the exact service SID before allowing server creation; candidate SID derivation is not proof of installed/enabled service identity.
- Verify `FILE_FLAG_FIRST_PIPE_INSTANCE` and `PIPE_REJECT_REMOTE_CLIENTS` on a real Windows-created pipe, and test same-name squatting rejection.
- Real native overlapped ConnectNamedPipe / ReadFile / WriteFile, client peer authentication, remote-client rejection, cross-session behavior, and Guardian/Gateway integration remain OPEN.
- H2-C remains FAIL / OPEN.


## r2 increment: native live security verifier and process identity gate

- Added src/xg_platform/windows_pipe_security.py with Win32PipeSecurityVerifier. Named Pipe handles are file objects, so the verifier queries GetSecurityInfo with SE_FILE_OBJECT (not the mutex adapter's SE_KERNEL_OBJECT).
- The verifier requests OWNER + DACL information from the live handle, requires a present, non-defaulted, protected DACL, parses each ACE with bounds checks, and accepts exactly two unflagged explicit ALLOW ACEs: SYSTEM and the pinned Guardian service SID, each with exact GENERIC_ALL. Deny/unsupported ACEs, inherited/flagged ACEs, duplicate/extra/missing trustees, wrong masks, NULL/absent DACL, malformed SID bounds, missing Owner, and an Owner outside SYSTEM/the pinned service SID are rejected.
- Win32PipeServerApi now uses this native verifier by default. An optional injected verifier remains available for deterministic tests only; production construction still requires the native verifier object to initialize on Windows.
- PipeServerFactory.create() now calls verify_process_service_identity() before CreateNamedPipeW. Native implementation resolves the installed NT SERVICE\XGPlatformGuardian SID using Windows account lookup, compares it to the pinned policy SID, and checks the current process token membership through GuardianServiceIdentity.assert_process_is_service. Missing service registration, disabled service SID, wrong token, or any query error fails closed before pipe creation.
- New tests cover exact pipe ACE policy, file-object information class, wrong/broad/extra/duplicate/deny/inherited ACEs, Owner allowlist, and identity false/exception preventing creation. Factory + Acceptor + Named Pipe focused suites: 76/76 PASS; compileall PASS.
- No native pipe was created. Native GetSecurityInfo verifier and token membership path are implemented but have not been exercised against a real Guardian service process because the service is not registered/enabled in this environment. Fake tests do not establish native OS behavior.


## r3 increment: remove the native verifier substitution seam

- Review found that the native Win32 server adapter still accepted an injected live_security_verifier callback. Although intended for tests, that constructor option could replace the built-in GetSecurityInfo verifier and create a production bypass seam.
- Removed the verifier injection parameter entirely from Win32PipeServerApi. Native construction now always instantiates Win32PipeSecurityVerifier and verify_live_security always delegates to that built-in verifier. Deterministic fake tests continue to inject a FakeServerApi at the PipeServerFactory boundary, not into the native OS adapter.
- Added a regression test asserting the native adapter constructor exposes no verifier override parameter.
- Focused Factory + Acceptor + Named Pipe + Security tests: 77/77 PASS; Python 3.12 compileall src tests PASS.
- This is a hardening change only; it does not exercise real CreateNamedPipeW, GetSecurityInfo on a real pipe handle, or a Guardian service token. H2-C remains FAIL / OPEN.


## r4 increment: bound ACE/SID parsing before Win32 dereference

- Hardened native live DACL parsing: validate `AclBytesInUse`, cumulative ACE bounds, minimum/aligned ACE size, and the complete 8-byte SID header before calling `GetLengthSid` or converting the SID.
- SID revision and sub-authority count are checked from the bounded header; the computed SID length must exactly match the ACE size. Unsupported ACEs still advance through the bounded ACL and are rejected by the exact two-ALLOW policy.
- Added regression coverage for valid SID length, truncated header, revision mismatch, excessive sub-authority count, ACE/SID size mismatch, and unaligned ACE size.
- This is parser hardening; it does not claim that a real pipe handle or Guardian service identity was exercised.


## r4 increment ? validate the mapped Named Pipe access mask (2026-12-20)
- A real Windows kernel probe created a uniquely named temporary Named Pipe using the pinned protected SDDL. `GetSecurityInfo(SE_FILE_OBJECT)` succeeded and returned exactly two explicit unflagged ALLOW ACEs, but each mask was `0x001F01FF`, not the source SDDL generic bit `0x10000000`.
- Windows had mapped SDDL `GA` to the Named Pipe file-object `FILE_ALL_ACCESS` mask before the live descriptor was queried. The prior verifier incorrectly compared the live mapped ACE mask to the unmapped generic constant and rejected the correctly created descriptor before reaching the intended Owner check.
- Updated the verifier to require exact `PIPE_FILE_ALL_ACCESS = 0x001F01FF`; broad, generic-unmapped, lesser, or extra rights remain rejected. The SDDL policy remains unchanged and still grants only SYSTEM and the exact pinned service SID.
- Updated unit cases to validate the object-type-mapped mask and reject raw GENERIC_ALL as a live mask.
- Native probe evidence: `CreateNamedPipeW` PASS; `GetSecurityInfo` Win32 status 0; ACL query PASS; ACE count 2; both ACE masks `0x001F01FF`. Initial verifier rejection exposed the mismatch; follow-up rerun is required to confirm it now proceeds to and rejects the untrusted Administrator Owner.
- This is a temporary kernel object probe only; no Guardian service registration, service token, production pipe name, client connection, SCM/ACL/TPM/system setting changes.


## r5 increment: explicit production Native factory entrypoint

- Added `PipeServerFactory.for_native_windows_service(service_sid=..., buffer_size=...)`. Unlike the general constructor (which remains an explicit deterministic-test seam), this production entrypoint accepts no API argument, constructs the built-in `Win32PipeServerApi` itself, and requires the exact adapter type (no subclass or duck-typed replacement).
- The entrypoint rejects non-Windows execution before adapter construction. Production composition must use this entrypoint; tests may continue to instantiate the general constructor with a FakeServerApi.
- Updated the historical r1 verifier-injection paragraph to mark it SUPERSEDED by r2/r3.
- This entrypoint does not register/start the Windows service and does not prove a real Guardian token or pipe has been validated.


### R4 ? Native ACL used-byte accounting hardening (2026-12-20)

- Review found that the live `GetSecurityInfo` parser bounded each ACE against `AclBytesInUse`, but did not require the reported ACE inventory to consume the complete used ACL region. A malformed/inconsistent ACL could therefore leave unaccounted used bytes after the last reported ACE.
- Added `_validate_acl_byte_accounting`: the reported ACE count must equal the enumerated size count; each ACE size must be an exact integer, at least the ACE header size and DWORD-aligned; cumulative sizes must remain within `AclBytesInUse`; and `8-byte ACL header + all ACE sizes` must equal `AclBytesInUse` exactly.
- The native parser now records every ACE size (including unsupported ACE types) and performs exact accounting before accepting the two-entry SYSTEM + pinned Guardian SID DACL. Unsupported ACE types still fail through the existing strict trustee/type validation.
- Added regression coverage for exact layout, count mismatch, missing/extra ACE sizes, trailing used bytes, unaligned sizes, and invalid used-byte bounds.
- Focused security tests: 9/9 PASS. Python 3.12 `compileall src tests`: PASS. Full offline platform suite: 781 tests / 33.992s / OK / exit 0.
- This is parser hardening and deterministic offline validation only. It does not constitute a real `GetSecurityInfo` call against a live Named Pipe handle. No pipe was created, no service registered or started, no Service SID enabled, no ACL/SCM/TPM/system configuration changed.
- H2-C remains FAIL / OPEN; real Guardian Service SID membership, live pipe Owner/DACL verification, CreateNamedPipeW/ConnectNamedPipe, and multi-process authenticated end-to-end validation remain outstanding.


### R5 ? Live Windows Named Pipe negative-path probe (2026-12-20)

- Added reproducible probe `tools/probes/probe_guardian_pipe_native_security.py`. It creates a uniquely named, unconnected local test pipe with a protected DACL containing only SYSTEM and the pinned Guardian SID candidate; sets `PIPE_REJECT_REMOTE_CLIENTS`, `FILE_FLAG_OVERLAPPED`, and `FILE_FLAG_FIRST_PIPE_INSTANCE`; invokes the built-in live verifier; then attempts a duplicate first-instance create and closes the original handle.
- Real Windows results: `CreateNamedPipeW` PASS; `GetSecurityInfo(SE_FILE_OBJECT)` executed against the live pipe handle; exact DACL validation passed and the expected interactive-process Owner was rejected by the SYSTEM/Guardian Owner allowlist; second `FILE_FLAG_FIRST_PIPE_INSTANCE` create was rejected with `ERROR_ACCESS_DENIED (5)`; `CloseHandle` PASS.
- The verifier's exception chain specifically ended with `pipe owner is not SYSTEM or the pinned service SID`, showing the live DACL parser passed before the expected Owner rejection.
- Python 3.12 compileall across `src`, `tests`, and `tools/probes`: PASS. This probe is a negative-path native kernel test only, not a production service test.
- No client connected; no Guardian service was registered or started; no Service SID was enabled; no SCM, ACL, TPM, firewall, port, account, or system configuration was changed. No credentials were read.
- H2-C remains FAIL / OPEN. Positive verification under the real Guardian service token, production composition, authenticated dual-process handshake, and full lifecycle remain outstanding.
