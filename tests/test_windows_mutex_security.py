from __future__ import annotations

import unittest

from xg_platform.windows_mutex_security import (
    GUARDIAN_MUTEX_ACCESS,
    MUTEX_ALL_ACCESS,
    GuardianMutexSecurityPolicy,
    MutexSecurityPolicyError,
    build_guardian_mutex_security_policy,
    validate_guardian_mutex_security_policy,
)
from xg_platform.windows_guardian_fence import (
    WAIT_OBJECT_0, WindowsGlobalMutexGuard, WindowsGuardianFenceError,
    _CtypesMutexApi,
)

VALID = "S-1-5-80-123456789-234567890-345678901-456789012-567890123"


class GuardianMutexSecurityPolicyTests(unittest.TestCase):
    def test_builds_protected_service_sid_dacl_with_create_mutex_required_access(self):
        policy = build_guardian_mutex_security_policy(VALID)
        self.assertEqual(policy.service_sid, VALID)
        self.assertTrue(policy.sddl.startswith("D:P"))
        self.assertIn("(A;;0x00120001;;;SY)", policy.sddl)
        self.assertIn(f"(A;;0x00120001;;;{VALID})", policy.sddl)
        self.assertNotIn(";;;BA)", policy.sddl)
        self.assertEqual(policy.desired_access, 0x00120001)
        self.assertEqual(policy.desired_access, GUARDIAN_MUTEX_ACCESS)
        self.assertNotEqual(policy.desired_access, MUTEX_ALL_ACCESS)

    def test_does_not_grant_broad_or_interactive_principals(self):
        policy = build_guardian_mutex_security_policy(VALID)
        for trustee in ("WD", "AU", "BU", "IU", "NU", "AN"):
            self.assertNotIn(f";;;{trustee})", policy.sddl)
        self.assertNotIn("GA", policy.sddl)
        self.assertNotIn("GW", policy.sddl)
        self.assertNotIn("GR", policy.sddl)

    def test_rejects_non_service_sid_forms(self):
        for sid in ("S-1-5-18", "S-1-5-32-544", "S-1-5-80-1-2-3-4",
                    "S-1-5-80-1-2-3-4-5-extra", "S-1-5-80--1-2-3-4-5",
                    "S-1-5-80-01-2-3-4-5", "", None, 123):
            with self.subTest(sid=sid):
                with self.assertRaises(MutexSecurityPolicyError):
                    build_guardian_mutex_security_policy(sid)

    def test_rejects_mutated_policy(self):
        policy = build_guardian_mutex_security_policy(VALID)
        forged = GuardianMutexSecurityPolicy(policy.service_sid, policy.sddl + "(A;;GA;;;WD)", policy.desired_access)
        with self.assertRaises(MutexSecurityPolicyError):
            validate_guardian_mutex_security_policy(forged)

    def test_revalidates_exact_policy(self):
        validate_guardian_mutex_security_policy(build_guardian_mutex_security_policy(VALID))

    def test_guard_native_composition_passes_exact_service_sid_policy_to_secure_api(self):
        class SecureApi:
            def __init__(self):
                self.policy = None
                self.releases = 0
            def create_mutex_secure(self, name, policy):
                self.policy = policy
                return 41
            def wait(self, handle, timeout_ms):
                return WAIT_OBJECT_0
            def current_thread_id(self):
                import threading
                return threading.get_native_id()
            def release(self, handle):
                self.releases += 1
                return True
            def close(self, handle):
                return True
        api = SecureApi()
        policy = build_guardian_mutex_security_policy(VALID)
        guard = WindowsGlobalMutexGuard.acquire(
            "Global\\XG.Guardian.SecurityPolicyTest", api=api,
            security_policy=policy,
        )
        self.assertIs(api.policy, policy)
        guard.release()
        self.assertEqual(api.releases, 1)

    def test_create_mutex_ex_requests_policy_access_and_verifies_new_or_existing_object(self):
        import ctypes
        for last_error in (0, 183):  # newly created and ERROR_ALREADY_EXISTS
            api = _CtypesMutexApi()
            calls = {}
            def convert(sddl, revision, out_descriptor, size):
                ctypes.cast(out_descriptor, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.c_void_p(0x1234)
                calls["sddl"] = sddl
                return 1
            def create(attributes, name, flags, desired_access):
                calls["name"] = name
                calls["flags"] = flags
                calls["desired_access"] = desired_access
                ctypes.set_last_error(last_error)
                return 0x777
            api._assert_current_process_service_identity = lambda policy: None
            api._convert_sddl = convert
            api._local_free = lambda value: 0
            api._create_ex = create
            api._read_and_validate_mutex_dacl = lambda handle, policy: calls.update(verified=(handle, policy))
            policy = build_guardian_mutex_security_policy(VALID)
            self.assertEqual(api.create_mutex_secure("Global\\XG.MutexSecurityTest", policy), 0x777)
            self.assertEqual(calls["desired_access"], 0x00120001)
            self.assertEqual(calls["flags"], 0)
            self.assertEqual(calls["verified"], (0x777, policy))
            self.assertIn("D:P", calls["sddl"])

    def test_create_mutex_ex_closes_and_quarantines_handle_when_live_acl_verification_fails(self):
        import ctypes
        api = _CtypesMutexApi()
        closed = []
        def convert(sddl, revision, out_descriptor, size):
            ctypes.cast(out_descriptor, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.c_void_p(0x1234)
            return 1
        api._assert_current_process_service_identity = lambda policy: None
        api._convert_sddl = convert
        api._local_free = lambda value: 0
        api._create_ex = lambda attributes, name, flags, access: 0x888
        api._read_and_validate_mutex_dacl = lambda handle, policy: (_ for _ in ()).throw(WindowsGuardianFenceError("DACL mismatch"))
        api.close = lambda handle: closed.append(handle) or False
        with self.assertRaises(WindowsGuardianFenceError):
            api.create_mutex_secure("Global\\XG.MutexAclMismatch", build_guardian_mutex_security_policy(VALID))
        self.assertEqual(closed, [0x888])
        self.assertEqual(api._quarantined_handles, [0x888])

    @unittest.skipUnless(__import__("os").name == "nt", "requires native Windows kernel objects")
    def test_native_existing_global_mutex_with_broad_dacl_is_rejected_and_closed(self):
        import ctypes
        import uuid
        api = _CtypesMutexApi()
        api._assert_current_process_service_identity = lambda policy: None
        policy = build_guardian_mutex_security_policy(VALID)
        name = "Global\\XG.MutexAclNativeProbe." + uuid.uuid4().hex
        descriptor = ctypes.c_void_p()
        broad_sddl = "D:P(A;;0x00120001;;;SY)(A;;0x00120001;;;AU)"
        if not api._convert_sddl(broad_sddl, 1, ctypes.byref(descriptor), None):
            raise ctypes.WinError(ctypes.get_last_error())
        keeper = 0
        try:
            attributes = api._security_attributes_type(
                ctypes.sizeof(api._security_attributes_type), descriptor, False
            )
            ctypes.set_last_error(0)
            value = api._create_ex(ctypes.byref(attributes), name, 0, policy.desired_access)
            error = ctypes.get_last_error()
            keeper = int(value) if value else 0
        finally:
            if descriptor.value and api._local_free(descriptor):
                raise WindowsGuardianFenceError("LocalFree failed for native probe descriptor")
        if not keeper:
            raise ctypes.WinError(error)
        try:
            with self.assertRaises(WindowsGuardianFenceError):
                api.create_mutex_secure(name, policy)
        finally:
            if api.close(keeper) is not True:
                raise WindowsGuardianFenceError("native probe keeper handle could not be closed")
        self.assertEqual(api._quarantined_handles, [])

    @unittest.skipUnless(__import__("os").name == "nt", "requires native Windows kernel objects")
    def test_native_exact_dacl_with_untrusted_owner_is_rejected(self):
        import ctypes
        import uuid
        api = _CtypesMutexApi()
        policy = build_guardian_mutex_security_policy(VALID)
        name = "Global\\XG.MutexOwnerNativeProbe." + uuid.uuid4().hex
        descriptor = ctypes.c_void_p()
        if not api._convert_sddl(policy.sddl, 1, ctypes.byref(descriptor), None):
            raise ctypes.WinError(ctypes.get_last_error())
        handle = 0
        try:
            attributes = api._security_attributes_type(
                ctypes.sizeof(api._security_attributes_type), descriptor, False
            )
            ctypes.set_last_error(0)
            value = api._create_ex(ctypes.byref(attributes), name, 0, 0x00020000)
            error = ctypes.get_last_error()
            handle = int(value) if value else 0
        finally:
            if descriptor.value and api._local_free(descriptor):
                raise WindowsGuardianFenceError("LocalFree failed for owner probe descriptor")
        if not handle:
            raise ctypes.WinError(error)
        try:
            try:
                api._read_and_validate_mutex_dacl(handle, policy)
            except WindowsGuardianFenceError as exc:
                self.assertIn("owner", str(exc).lower())
            else:
                self.skipTest("the current process token owner is an explicitly trusted SID")
        finally:
            if api.close(handle) is not True:
                raise WindowsGuardianFenceError("native owner probe handle could not be closed")

    def test_live_acl_verification_exception_with_close_exception_quarantines_handle(self):
        import ctypes
        api = _CtypesMutexApi()
        api._assert_current_process_service_identity = lambda policy: None
        def convert(sddl, revision, out_descriptor, size):
            ctypes.cast(out_descriptor, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.c_void_p(0x1234)
            return 1
        api._convert_sddl = convert
        api._local_free = lambda value: 0
        api._create_ex = lambda attributes, name, flags, access: 0x999
        api._read_and_validate_mutex_dacl = lambda handle, policy: (_ for _ in ()).throw(WindowsGuardianFenceError("ACL read failed"))
        def close_raises(handle):
            raise OSError("CloseHandle failed")
        api.close = close_raises
        with self.assertRaises(WindowsGuardianFenceError):
            api.create_mutex_secure("Global\\XG.MutexAclReadFailure", build_guardian_mutex_security_policy(VALID))
        self.assertEqual(api._quarantined_handles, [0x999])

    def test_native_mutex_identity_is_guardian_not_gateway(self):
        from unittest.mock import patch
        from xg_platform import windows_service_identity as identity_module
        guardian_sid = VALID
        gateway_sid = "S-1-5-80-987654321-987654321-987654321-987654321-987654321"
        seen = []
        class FakeGuardianIdentity:
            def resolve_sid(self):
                seen.append("resolved_guardian")
                return guardian_sid
            def assert_process_is_service(self, pid, sid):
                seen.append(("token", pid > 0, sid))
        api = _CtypesMutexApi()
        with patch.object(identity_module, "GuardianServiceIdentity", FakeGuardianIdentity):
            api._assert_current_process_service_identity(build_guardian_mutex_security_policy(guardian_sid))
            self.assertEqual(seen[0], "resolved_guardian")
            self.assertEqual(seen[1][0:1], ("token",))
            self.assertEqual(seen[1][2], guardian_sid)
            seen.clear()
            with self.assertRaises(WindowsGuardianFenceError):
                api._assert_current_process_service_identity(build_guardian_mutex_security_policy(gateway_sid))
            self.assertEqual(seen, ["resolved_guardian"])

    def test_native_creation_requires_resolved_service_sid_and_current_token_membership(self):
        api = _CtypesMutexApi()
        called = []
        api._assert_current_process_service_identity = lambda policy: (_ for _ in ()).throw(WindowsGuardianFenceError("service identity unavailable"))
        api._convert_sddl = lambda *args: called.append("ConvertSDDL") or True
        with self.assertRaises(WindowsGuardianFenceError):
            api.create_mutex_secure("Global\\XG.MutexRequiresServiceIdentity", build_guardian_mutex_security_policy(VALID))
        self.assertEqual(called, [])

    def test_unsecured_native_create_mutex_entrypoint_is_disabled(self):
        api = _CtypesMutexApi()
        with self.assertRaises(WindowsGuardianFenceError):
            api.create_mutex("Global\\XG.UnsecuredPathDisabled")

    def test_native_api_contract_cannot_be_used_without_explicit_policy(self):
        class NativeLikeApi:
            requires_security_policy = True
            def __init__(self):
                self.called = False
            def create_mutex(self, name):
                self.called = True
                return 41
        api = NativeLikeApi()
        with self.assertRaises(WindowsGuardianFenceError):
            WindowsGlobalMutexGuard.acquire(
                "Global\\XG.Guardian.SecurityPolicyMissing", api=api,
            )
        self.assertFalse(api.called)

    def test_native_like_api_cannot_fallback_to_unsecured_create_even_with_policy(self):
        class NativeLikeApi:
            requires_security_policy = True
            def __init__(self): self.called = False
            def create_mutex(self, name):
                self.called = True
                return 41
        api = NativeLikeApi()
        with self.assertRaises(WindowsGuardianFenceError):
            WindowsGlobalMutexGuard.acquire(
                "Global\\XG.Guardian.SecurityPolicyMissingSecureMethod", api=api,
                security_policy=build_guardian_mutex_security_policy(VALID),
            )
        self.assertFalse(api.called)

    def test_invalid_policy_is_rejected_before_native_acquisition(self):
        class SecureApi:
            def __init__(self): self.called = False
            def create_mutex_secure(self, name, policy):
                self.called = True
                return 41
        api = SecureApi()
        forged = GuardianMutexSecurityPolicy(VALID, "D:(A;;GA;;;WD)", GUARDIAN_MUTEX_ACCESS)
        with self.assertRaises(WindowsGuardianFenceError):
            WindowsGlobalMutexGuard.acquire(
                "Global\\XG.Guardian.SecurityPolicyForged", api=api,
                security_policy=forged,
            )
        self.assertFalse(api.called)


if __name__ == "__main__":
    unittest.main()
