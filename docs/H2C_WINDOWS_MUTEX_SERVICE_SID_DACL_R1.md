# H2-C Windows Guardian Mutex Service SID DACL r1

Date: 2026-12-20
Status: OFFLINE COMPOSITION + NATIVE DACL PROBE / PRELIMINARY / OPEN

## Policy module

Added src/xg_platform/windows_mutex_security.py:
- accepts only canonical NT SERVICE SID form S-1-5-80 plus exactly five numeric subauthorities;
- builds a protected DACL (D:P);
- grants access only to LocalSystem (SY), Builtin Administrators (BA), and the one explicitly supplied service SID;
- rejects Everyone, Authenticated Users, Users, Interactive, Network, Anonymous and arbitrary caller-supplied trustees;
- validates the immutable policy value again at the native adapter boundary.

CreateMutexW access-mask compatibility:
- CreateMutexW obtains a MUTEX_ALL_ACCESS handle. A DACL granting only SYNCHRONIZE | MUTEX_MODIFY_STATE may cause CreateMutexW itself to fail with ERROR_ACCESS_DENIED.
- The policy therefore uses the explicit MUTEX_ALL_ACCESS mask 0x001F0001 for the three trusted trustees, not the generic GA alias.
- This is a deliberate API-compatibility tradeoff. If narrower rights are required, a separately reviewed NtCreateMutant/native adapter should request an explicit reduced access mask; do not silently under-grant the CreateMutexW path.

## Native integration

Updated src/xg_platform/windows_guardian_fence.py:
- WindowsGlobalMutexGuard.acquire accepts a typed security_policy.
- The default native _CtypesMutexApi path refuses acquisition without an explicit Service SID DACL policy.
- ConvertStringSecurityDescriptorToSecurityDescriptorW creates a self-relative security descriptor; SECURITY_ATTRIBUTES passes it to CreateMutexW; LocalFree releases the temporary descriptor after the create call.
- ERROR_ALREADY_EXISTS is fail-closed. CreateMutexW does not replace the DACL of an existing named object, so the returned non-owning handle is closed and acquisition is rejected. If CloseHandle fails, the handle is retained in an adapter quarantine list.
- An explicit injected fake/test API remains available for offline unit tests. It is not evidence of production Windows service identity.

## Tests

- tests/test_windows_mutex_security.py: 8/8 PASS.
- Existing Windows Mutex / process observer tests: 34/34 PASS.
- Combined targeted tests: 42/42 PASS.
- Python 3.12 compileall: PASS.
- Full offline platform unittest suite: 712/712 PASS, 33.936s; Python 3.12 compileall PASS.

## Native Windows evidence

On the authorized Windows 11 PC, with a unique disposable Global mutex name and a synthetic test Service SID:
1. SDDL conversion and secure CreateMutexW -> WaitForSingleObject -> same-thread ownership assertion -> ReleaseMutex -> CloseHandle: PASS.
2. GetSecurityInfo(SE_KERNEL_OBJECT, DACL_SECURITY_INFORMATION) readback: PASS. Actual DACL string:
   D:P(A;;0x1f0001;;;SY)(A;;0x1f0001;;;BA)(A;;0x1f0001;;;S-1-5-80-123456789-234567890-345678901-456789012-567890123)
3. DACL readback confirms protected DACL, SYSTEM, Builtin Administrators, and exactly the synthetic Service SID; no Everyone/Authenticated Users/Users/Interactive/Network/Anonymous ACE.
4. A pre-existing same-name mutex created with default/untrusted DACL was not reused: secure acquisition received ERROR_ALREADY_EXISTS, closed its returned non-owning handle, and failed closed.

Limitations:
- The Service SID is synthetic/test-only. No Windows service has been registered and no real service token contains this SID as an enabled service SID in this test.
- The probe process was authorized through the Administrators ACE; it does not prove service-SID-only access or denial for an ordinary non-admin principal. Windows owner semantics may also grant the object creator implicit READ_CONTROL/WRITE_DAC rights unless an OWNER RIGHTS ACE changes that behavior; in production, object creation must occur inside the dedicated Guardian service token, not an interactive setup process.
- No DACL was applied to an existing object, no service account/token/ACL/system configuration was changed, and no service was installed or started.
- LocalSystem and local Administrators are intentionally trusted. This policy is not designed to defend against a malicious local administrator or SYSTEM.
- The DACL gives MUTEX_ALL_ACCESS to the service SID because of CreateMutexW semantics; it permits that trusted service SID to alter the object DACL/owner. Threat model and service hardening still require review.
- Service SID name derivation, actual service token configuration, service SID type (UNRESTRICTED/RESTRICTED), cross-session namespace access, and non-admin negative tests remain OPEN.

## Required next gates

1. Decide and freeze the exact Windows service name before deriving the real NT SERVICE SID. Do not invent a service name or install a service just to test.
2. Resolve that service name to its actual service SID read-only (LookupAccountNameW for NT SERVICE\<service-name> or sc.exe showsid); verify canonical SID and compare against approved deployment manifest.
3. When a dedicated test service identity is formally approved, test a real service token with the service SID enabled; verify access succeeds for that identity and is denied for an ordinary non-admin user.
4. Test restricted service SID mode and service SID isolation semantics; ensure required ACE is present in both normal/restricted access-check paths.
5. Verify cross-session Global namespace behavior and DACL persistence/ownership without reusing pre-existing names.
6. Reassess whether CreateMutexW MUTEX_ALL_ACCESS is acceptable or whether a narrower native NtCreateMutant path is justified.
7. Only after independent audit may a service installation/ACL change be proposed. No such action is authorized by this increment.

Overall H2-C remains FAIL / OPEN. No production service, TPM, credentials, workers, Gateway, Listener, trading or payment actions were used.
