# H2-C Guardian Service SID Deterministic Candidate Derivation r1

## Scope

This change adds a deterministic, offline candidate derivation for the platform's pinned Windows service names. It does not install, register, start, or configure a Windows service.

## Algorithm source

Microsoft [MS-LSAT] specifies the service-name mapping as: uppercase the ServiceName, convert to UTF-16, compute SHA-1, interpret the digest as five unsigned 32-bit subauthorities, and form `S-1-5-80-h0-h1-h2-h3-h4`.

Reference: https://learn.microsoft.com/en-us/openspecs/windows_protocols/ms-lsat/252cb6b0-2edc-4403-9d75-5b2786ba859e

Implementation uses UTF-16LE and five little-endian uint32 values, matching the published `ALG` vector in MS-LSAT:
`S-1-5-80-2387347252-3645287876-2469496166-3824418187-3586569773`.

An independent Windows PowerShell/.NET implementation (`Encoding.Unicode`, `SHA1.ComputeHash`, `BitConverter.ToUInt32`) reproduced the ALG, Guardian, and Gateway values byte-for-byte. This is an independent algorithm cross-check, not an `sc.exe showsid` query and not proof of service registration or token membership.

## Implementation

- `derive_service_sid_candidate()` accepts only 1..256 ASCII letters, digits, dot, underscore, or hyphen. The platform's pinned service names are ASCII; narrowing the grammar avoids Unicode casing differences.
- `GuardianServiceIdentity.derive_sid_candidate()` and `ServiceIdentity.derive_sid_candidate()` expose candidates for the separately pinned Guardian and Gateway names.
- Candidate derivation is deliberately separate from `resolve_sid()`. No candidate fallback was added to `_Win32IdentityApi`, and native mutex acquisition still requires actual Windows account SID resolution plus current-process token membership.

## Derived candidates (not yet Windows-verified)

- `XGPlatformGuardian`: `S-1-5-80-1799448623-2245321918-2586665950-187718447-2671723986`
- `XGPlatformGateway`: `S-1-5-80-1812981769-1204028549-3106998473-4119359798-117355323`

These are algorithmic candidates only until independently compared with `sc.exe showsid` on Windows. A candidate does not prove that the service exists, that its Service SID type is enabled, or that a process token contains the SID.

## Verification

- Microsoft MS-LSAT `ALG` known vector: PASS.
- Guardian/Gateway candidates differ; lowercase names produce same candidates: PASS.
- Invalid names and ambiguous characters rejected: PASS.
- Python 3.12 compileall `src tests`: PASS.
- Focused identity + mutex security + Guardian fence suites: 76/76 PASS.
- Full offline platform unittest suite: 729 tests, 33.896s, exit code 0, OK.
- Expected argparse usage/error output is emitted by a negative CLI validation test rejecting an unsupported `payment` action; it is not a suite failure.

## Open / not verified

- The previously observed `LookupAccountNameW` error 1332 remains unresolved.
- The Windows `sc.exe showsid XGPlatformGuardian` / `XGPlatformGateway` and `sc.exe query XGPlatformGuardian` read-only request is still awaiting explicit confirmation on the Windows device; it has not executed.
- No service was registered or started; no Service SID type, ACL, privilege, firewall, port, TPM, or system configuration was changed.
- No cross-session native mutex test was performed. Existing native probes remain same-logon-session tests.
- No positive test proves a real Guardian service token contains the derived SID.
- H2-C remains FAIL / OPEN; this change is not production acceptance.
