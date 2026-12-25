# H2-C Guardian Global Mutex CreateMutexExW + Live Security Descriptor Verification r1

Date: 2026-12-20
Status: IMPLEMENTED / OFFLINE + NATIVE NEGATIVE-PATH VERIFIED / DEPLOYMENT OPEN

## 1. Unified security policy

Files:
- src/xg_platform/windows_service_identity.py
- src/xg_platform/windows_mutex_security.py
- src/xg_platform/windows_guardian_fence.py
- tests/test_windows_mutex_security.py
- tests/test_windows_service_identity.py

The previous implementation had inconsistent policy paths: one DACL contract allowed only SYSTEM + expected service SID with 0x00100001, windows_mutex_security.py still allowed BUILTIN\Administrators and MUTEX_ALL_ACCESS, and native creation used CreateMutexW without verifying the actual kernel object.

The policy is now unified:
- Principals: exactly LocalSystem (SY) and the exact expected XGPlatformGuardian service SID.
- Protected DACL: D:P, no inherited ACEs.
- Access mask: 0x00120001 = SYNCHRONIZE (0x00100000) | MUTEX_MODIFY_STATE (0x1) | READ_CONTROL (0x00020000).
- READ_CONTROL is required because the same handle queries its live security descriptor before use.
- The object owner must independently be either LocalSystem or the exact expected service SID. An untrusted owner can generally rewrite the DACL even if the current ACE list looks correct.
- BUILTIN\Administrators, Everyone, Authenticated Users, Users, Interactive, Network, arbitrary extra trustees, extra rights, inherited ACEs, deny ACEs, duplicate entries and mismatched service SIDs are rejected.
- Service SID parser requires five canonical 32-bit subauthorities; leading-zero and overflow forms are rejected.

## 2. Native creation and live object verification

_CtypesMutexApi uses CreateMutexExW with:
- explicit SECURITY_ATTRIBUTES;
- the protected SDDL-derived security descriptor;
- dwFlags=0;
- dwDesiredAccess=0x00120001.

The old unsecured CreateMutexW entrypoint is disabled. A native-like adapter that declares a security policy requirement but lacks create_mutex_secure is rejected; supplying a policy to an unsecured adapter is also rejected.

After CreateMutexExW returns a handle, both newly created and pre-existing named mutex objects are checked from the actual handle:
- GetSecurityInfo(SE_KERNEL_OBJECT, OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION);
- reject absent/NULL owner or DACL;
- GetSecurityDescriptorControl requires SE_DACL_PRESENT and SE_DACL_PROTECTED and rejects SE_DACL_DEFAULTED;
- GetAclInformation/GetAce enumerate every ACE;
- only ACCESS_ALLOWED_ACE_TYPE is accepted;
- AceFlags must be zero;
- GetLengthSid must match the ACE's exact SID byte bounds;
- ConvertSidToStringSidW yields each trustee SID;
- validate_guardian_mutex_acl_entries requires exactly SYSTEM + the exact expected service SID, both with exact 0x00120001 mask;
- validate_guardian_mutex_owner_sid requires the owner to be exactly SYSTEM or the expected service SID.

An existing object is not trusted from the SECURITY_ATTRIBUTES supplied to CreateMutexExW (Windows ignores creation attributes when the named object already exists). Its live owner and DACL are independently read and must match exactly. Mismatch or query failure closes and rejects the handle. If CloseHandle fails or raises, the handle is retained in a quarantine list. Unexpected nonzero last-error values other than ERROR_ALREADY_EXISTS are also rejected.

The native API resolves NT SERVICE\XGPlatformGateway using ServiceIdentity.resolve_sid and verifies the current process token contains that exact Guardian service SID before it will create/open a mutex. This prevents a caller-supplied but unrelated service SID from authorizing the current process.

## 3. Verification evidence

- Python 3.12 compileall src tests: PASS.
- Focused Windows mutex/security + service identity + Guardian mutex/process observer suites: 68/68 PASS.
- Full platform offline unittest suite: 721/721 PASS, 33.901s.
- Windows-only test test_native_existing_global_mutex_with_broad_dacl_is_rejected_and_closed: PASS. A unique temporary Global mutex with a deliberately broad Authenticated Users ACE is opened through the secure path; GetSecurityInfo reads the live descriptor, detects the DACL mismatch, rejects the object and closes the temporary handle.
- Windows-only test test_native_exact_dacl_with_untrusted_owner_is_rejected: PASS. A unique temporary Global mutex is created with the exact strict DACL but with the interactive test process as owner; the DACL passes, but the live owner SID check rejects it because that owner could rewrite the DACL. The temporary handle is closed.
- Additional native probes:
  - LIVE_GETSECURITYINFO_DACL_REJECTION=PASS;
  - EXISTING_OBJECT_DACL_VERIFICATION=PASS;
  - SQUATTED_OBJECT_REJECTED=PASS;
  - LIVE_OWNER_VERIFICATION=PASS;
  - UNTRUSTED_CREATOR_OWNER_REJECTED=PASS;
  - TEMP_GLOBAL_MUTEX_CLOSED=PASS.
- Native service-identity gate probe using a unique, never-created mutex name: FAIL_CLOSED as expected. LookupAccountNameW for NT SERVICE\XGPlatformGateway returned Win32 error 1332 (account name could not be mapped); no mutex was created and the process-local guard registry was clean.
- No service was registered or started. No service SID type was enabled. No system ACL, privilege, firewall, port, TPM, credential, account, or production setting was changed.

## 4. Important boundaries / OPEN

1. The actual NT SERVICE\XGPlatformGateway SID is not currently resolvable on this Windows installation (LookupAccountNameW error 1332). Therefore the real secure create/open path correctly refuses to proceed before CreateMutexExW. A real service deployment/identity setup is required before positive native service-principal verification can be performed.
2. Native live-object probes deliberately used unique temporary Global mutexes: one with a broad Authenticated Users DACL, another with the exact strict DACL but an untrusted interactive owner. These prove negative-path DACL and owner rejection, not successful creation under the real service token.
3. No SCM service was registered or started; no service SID was activated in a token.
4. The Python/native adapter is still not an independent Guardian process. It is not a security boundary against arbitrary same-process native/Python code.
5. The process observer still proves PID + creation FILETIME, not service token identity for the prior process. Service SID identity is checked for the current process at mutex create/open time.
6. Cross-session, high-contention, timeout, access-denied, malformed native ACL and CloseHandle failure stress remains open.
7. TPM, independent Guardian process, authenticated IPC/Named Pipe, SCM lifecycle, ACL deployment, real Listener/Gateway/Worker/Pipe composition remain unimplemented.

H2-C remains FAIL / OPEN. This increment implements the native API and actual existing-object owner+DACL verification path, but the platform is not deployed under its intended service principal and is not production accepted.

## 5. Chat 5 independent read-only audit handoff

Checkpoint:
backups/h2c_guardian_mutex_createex_dacl_verify_r1_20261220.zip

The final SHA-256 is recorded in the Notion project handoff to avoid a self-referential package hash.

Please independently verify:
1. ZIP SHA, CRC, entry count, duplicate/unsafe paths and exact source/test/doc file list.
2. Unified policy contains only SY and exact expected service SID; mask exactly 0x00120001; no BA or broad trustees.
3. CreateMutexExW signature, SECURITY_ATTRIBUTES/descriptor lifetime, requested access, descriptor LocalFree handling and failure close/quarantine.
4. Existing object path reads live owner + DACL using GetSecurityInfo; does not trust SECURITY_ATTRIBUTES on ERROR_ALREADY_EXISTS.
5. DACL parser rejects null/unprotected/defaulted DACL, deny/unsupported ACE, inherited flags, malformed SID bounds, extra/missing ACE, wrong SID and excess rights.
6. Owner validation rejects all owners other than SYSTEM and exact expected service SID.
7. Secure path refuses to fall back to CreateMutexW or a native-like adapter without create_mutex_secure.
8. Current process service SID resolution + token membership is required before native mutex creation/open.
9. Native negative probes used unique temporary Global mutexes and closed handles; they prove rejection, not successful creation under the real service SID.
10. LookupAccountNameW error 1332 is accurately reported; no service registration/start or service SID activation occurred.
11. Confirm 68/68 focused and 721/721 full offline suite evidence; report PASS/FAIL/OPEN with P0/P1/P2.

Read-only only. Do not edit mainline files, register/start services, alter system ACLs, change service SID type, inspect credentials, access TPM or run production services.


## r2 correction: pin the Guardian service identity, not Gateway

A source-of-truth review found that the repository defines two distinct virtual service identities:
- Gateway: NT SERVICE\\XGPlatformGateway, used for Gateway-side IPC peer identity.
- Guardian: NT SERVICE\\XGPlatformGuardian, intended OS-resource owner.

The r1 mutex code incorrectly reused ServiceIdentity (Gateway). That is not an acceptable principal for the Guardian-owned Global Mutex. r2 adds a separate immutable GuardianServiceIdentity pinned to XGPlatformGuardian and changes the native mutex preflight to resolve that account and verify the current process token contains its SID. Gateway ServiceIdentity and Gateway pipe-peer behavior remain unchanged.

Regression tests prove:
- GuardianServiceIdentity resolves only NT SERVICE\\XGPlatformGuardian and rejects Gateway identity construction.
- The mutex native preflight accepts only the Guardian SID and rejects a different, otherwise syntactically valid Gateway SID before token membership is accepted.
- The actual Guardian account lookup on this Windows host currently fails closed with LookupAccountNameW Win32 error 1332. This is expected because the service is not registered; no service registration or configuration was attempted.

The r1 SHA is superseded by the r2 checkpoint. Do not use the r1 package for current audit.


## r2 final verification and independent audit handoff

- Python 3.12 compileall src tests: PASS.
- Focused suites (windows_service_identity + windows_mutex_security + windows_guardian_fence): 71/71 PASS.
- Full platform offline unittest suite: 724/724 PASS, 33.793s.
- Read-only actual Guardian virtual-account lookup: NT SERVICE\\XGPlatformGuardian -> LookupAccountNameW error 1332; native create remains fail closed before CreateMutexExW.
- No native positive-path service token test is possible until the real Guardian service identity exists. No service was registered or started and no system security configuration changed.
- This r2 checkpoint is the authoritative audit target: backups/h2c_guardian_mutex_guardian_service_identity_r2_20261220.zip.

Chat 5: independently read-only verify the r2 ZIP and SHA in the Notion project page; inspect the new GuardianServiceIdentity pin and ensure Gateway ServiceIdentity remains unchanged; verify _CtypesMutexApi preflight uses GuardianServiceIdentity and rejects a Gateway SID even when syntactically valid; confirm compileall, 71/71 focused and 724/724 full offline suite evidence; confirm the real Guardian account lookup error 1332 and fail-closed behavior. Also assess whether any historical r1 wording in this report could still be mistaken for current behavior. Do not edit source, register/start services, alter ACLs, inspect credentials, access TPM or run production services.

H2-C remains FAIL / OPEN. Cross-session/high-contention native stress and real SCM/service token deployment remain separate future work; the r2 identity correction does not close those gates.


## r3 offline concurrency regression additions (full-suite verification pending)

Two new deterministic regression tests were added to tests/test_windows_guardian_fence.py:
1. A 32-thread same-name acquisition race blocks the single winner inside create_mutex while all other contenders race the process-local registry. Expected invariant: exactly one create/acquire/release/close; 31 contenders are rejected; registry is empty after release.
2. If a timed-out unowned handle cannot be closed, its registry entry remains quarantined and a second acquisition of the same name is rejected; ReleaseMutex is never called.

Focused verification after these additions:
- Python 3.12 compileall src tests: PASS.
- Focused windows_service_identity + windows_mutex_security + windows_guardian_fence suites: 73/73 PASS.

A 25-round repeat of the 32-thread race (800 contender attempts) followed by the full platform suite was launched, but the remote process result has not yet returned. Do not treat the repeated race or the full-suite run as PASS until the terminal result is captured. The previously verified 724/724 full suite predates these two additional tests. This explicit pending status prevents stale evidence from being presented as current.

H2-C remains FAIL / OPEN. These are offline process-local concurrency tests, not cross-session or native kernel-object contention tests.


## r4 deterministic concurrency test correction and final verification

The first r3 25-round stress attempt exposed a flaw in the test harness, not a platform PASS: the winner released the mutex immediately, allowing a later contender to become a second sequential winner. The test was corrected so the winning thread holds the acquired guard until all 31 losing contenders have observed the occupied registry and been rejected. The create gate is released before joining threads, avoiding a test-harness deadlock.

Final verification after the correction:
- Deterministic 32-thread same-name acquisition race repeated 25 times: 25/25 PASS, 800 contender attempts.
- Focused suites (windows_service_identity + windows_mutex_security + windows_guardian_fence): 73/73 PASS.
- Python 3.12 compileall src tests: PASS.
- Full platform offline unittest suite: 726 tests, 33.737s, OK.
- The full suite emits an expected argparse usage/error message from a negative CLI validation test (unsupported payment action); the test suite itself completed OK with exit code 0.

The corrected r4 checkpoint supersedes r3. These remain process-local registry and offline fake-contract tests; they do not prove cross-session kernel Mutex security, real Guardian service token access, SCM lifecycle, TPM, or production Guardian isolation. H2-C remains FAIL / OPEN.


## r5 real Windows kernel Mutex contention and access probes

Added reproducible opt-in probe: tests/native_windows_mutex_probe.py. It creates uniquely named temporary Global\ Mutex objects and removes all handles/temp files on completion. It is not part of ordinary offline unittest discovery.

Actual Windows native results:
- Eight independent Python worker processes each opened the same temporary Global\ Mutex and completed 30 acquire/release cycles: 240 total acquisitions, zero overlapping critical-section marker files. MULTIPROCESS_NATIVE_STRESS=PASS.
- Parent held a temporary Global\ Mutex; child OpenMutexW succeeded, WaitForSingleObject returned WAIT_TIMEOUT while held, then returned WAIT_OBJECT_0 after parent release; child released and closed handle. NATIVE_WAIT_TIMEOUT_AND_RECOVERY=PASS.
- A temporary mutex created with a protected DACL granting only SYSTEM and a synthetic test Service SID rejected the interactive test process OpenMutexW request for SYNCHRONIZE|MUTEX_MODIFY_STATE with ERROR_ACCESS_DENIED (5). This is a negative access check only; the synthetic SID is not the Guardian service SID and does not prove real service-token access. NATIVE_MUTEX_ACCESS_DENIED=PASS.
- All worker handles, parent/child handles, restricted-object handles and security descriptor allocations were closed/freed; no persistent service, ACL, account, port, TPM or system configuration was changed.
- Cross-session behavior remains OPEN: all processes ran in the same Windows logon session. No second user/session was created or impersonated.

Verification after adding the reproducible native probe:
- Python 3.12 compileall src tests: PASS.
- Full platform offline unittest: 726 tests, 33.936s, OK.
- The probe is opt-in and uses temporary Global objects; it does not use GuardianServiceIdentity or the production secure adapter because the actual Guardian service SID remains unresolved (LookupAccountNameW 1332).

H2-C remains FAIL / OPEN. Native same-session kernel contention, WAIT_TIMEOUT recovery and a negative DACL access check are useful evidence but do not close real Guardian service-token positive path, cross-session access, SCM, TPM, isolated Guardian process, authenticated IPC, or production resource lifecycle gates.


## r6 reproducible native WAIT_ABANDONED recovery probe

Extended tests/native_windows_mutex_probe.py with a two-process abandoned-owner test. Parent creates and retains a unique temporary Global\ Mutex handle. Child opens the same object, acquires ownership, signals the parent, and deliberately exits via os._exit without ReleaseMutex or CloseHandle. After child process termination, the parent waits on the retained handle and receives WAIT_ABANDONED, then releases the recovered mutex and closes its handle.

Actual Windows result: NATIVE_TWO_PROCESS_WAIT_ABANDONED=PASS. The complete opt-in native probe was rerun and all subprobes passed: 8-process/240-acquisition contention (zero overlap), WAIT_TIMEOUT followed by successful acquisition after release, two-process WAIT_ABANDONED, restricted-DACL ERROR_ACCESS_DENIED=5, and cleanup. Python 3.12 compileall src tests PASS.

This proves the kernel's abandoned-mutex signal under this controlled two-process test. It does not prove that the production Guardian owner gate, prior-owner identity disposition, service token, or independent Guardian process is correctly integrated. All test processes ran in one logon session; cross-session remains OPEN. The most recent full platform offline suite remains 726/726 PASS (33.936s); this r6 change only extends the opt-in native probe, which is not part of unittest discovery.
