# H2-C Guardian Global Mutex DACL Contract r1

Date: 2026-12-20
Status: OFFLINE CONTRACT + NATIVE SDDL PARSE / OPEN

## Change

Updated:
- src/xg_platform/windows_service_identity.py
- tests/test_windows_service_identity.py

Added:
- GUARDIAN_MUTEX_ACCESS = SYNCHRONIZE | MUTEX_MODIFY_STATE (0x00100001)
- build_guardian_mutex_sddl(service_sid)
- validate_guardian_mutex_acl_entries(entries, expected_service_sid)

The generated protected DACL is:
D:P(A;;0x00100001;;;SY)(A;;0x00100001;;;<exact pinned service SID>)

Only LocalSystem and the exact caller-supplied/pinned service SID are allowed. The ACL snapshot validator requires exactly two explicit ALLOW ACEs, zero ACE flags, exact minimum access mask, no duplicate trustee, no inherited ACE, no deny ACE, no broad principal, and exact match to expected_service_sid. A different but syntactically valid NT SERVICE SID is rejected.

The mask is intentionally narrow for CreateMutexExW: SYNCHRONIZE (0x00100000) and MUTEX_MODIFY_STATE (0x1). The current adapter still uses CreateMutexW with default SECURITY_ATTRIBUTES; this new contract is not yet wired into native mutex creation. CreateMutexW requests MUTEX_ALL_ACCESS, so it cannot be claimed compatible with this narrow DACL. A future native implementation must use CreateMutexExW with the exact desired access and must verify the security descriptor of an already-existing named object before trusting it.

## Evidence

- Windows service identity + Windows Guardian mutex/process observer targeted tests: 50/50 PASS before final expected-SID pinning.
- Final Windows service identity suite after expected-SID pinning: 17/17 PASS.
- Python 3.12 compileall: PASS.
- Full platform offline unittest suite: 708/708 PASS, 32.699s.
- On the Windows 11 PC, Windows Advapi32 ConvertStringSecurityDescriptorToSecurityDescriptorW parsed the generated SDDL and ConvertSecurityDescriptorToStringSecurityDescriptorW round-tripped it: NATIVE_SDDL_PARSE=PASS.
- Native SDDL parse used a syntactically valid synthetic service SID for parser validation only. It did not resolve the actual service SID, create a service, create/apply a mutex ACL, inspect a live object's DACL, or change any OS security configuration.

## Explicit non-claims / remaining gates

1. No CreateMutexExW secured creation path is wired into WindowsGlobalMutexGuard.
2. No GetSecurityInfo/GetSecurityDescriptorDacl native reader is implemented to verify a pre-existing mutex object. Existing-object squatting / unexpected DACL must fail closed before any owner operation.
3. No actual NT SERVICE\XGPlatformGateway service SID was resolved or enabled in a service token. Service SID type configuration is not installed or changed.
4. No SCM service was registered/started; no ACL, privilege, account, firewall or system setting was changed.
5. The current native CreateMutexW path still uses default security attributes and therefore remains unsuitable for production.
6. Python object/closure boundaries remain in-process only; independent Guardian process and authenticated IPC remain required.
7. No TPM, credentials, production Listener/Gateway, worker, pipe, trading or payment action was used.

H2-C remains FAIL / OPEN. This increment is a strict offline ACL contract and native SDDL parser check, not an applied or verified OS access-control boundary.
