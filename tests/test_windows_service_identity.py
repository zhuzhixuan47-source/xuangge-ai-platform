import unittest

from xg_platform.windows_service_identity import (
    SERVICE_ACCOUNT, SERVICE_NAME, ServiceIdentity, ServiceIdentityError,
    GUARDIAN_SERVICE_ACCOUNT, GUARDIAN_SERVICE_NAME, GuardianServiceIdentity,
    assert_expected_peer_pid, build_pipe_sddl, validate_service_sid,
    derive_service_sid_candidate,
    assert_service_binary_acl, validate_service_binary_write_acl,
    SYSTEM_SID, BUILTIN_ADMINISTRATORS_SID,
    GUARDIAN_MUTEX_ACCESS, build_guardian_mutex_sddl,
    validate_guardian_mutex_acl_entries, validate_guardian_mutex_owner_sid,
)

SERVICE_SID = "S-1-5-80-123456789-123456789-123456789-123456789-123456789"


class FakeIdentityApi:
    def __init__(self, sid=SERVICE_SID, members=None):
        self.sid = sid
        self.members = members if members is not None else {4242: True}
        self.resolved_accounts = []
        self.checked = []

    def resolve_account_sid(self, account_name):
        self.resolved_accounts.append(account_name)
        return self.sid

    def process_has_sid(self, process_id, sid):
        self.checked.append((process_id, sid))
        return self.members.get(process_id, False)


class WindowsServiceIdentityTests(unittest.TestCase):
    def test_service_identity_is_pinned(self):
        identity = ServiceIdentity()
        self.assertEqual(identity.service_name, SERVICE_NAME)
        self.assertEqual(identity.account_name, SERVICE_ACCOUNT)
        with self.assertRaises(ServiceIdentityError):
            ServiceIdentity(service_name="OtherService", account_name=r"NT SERVICE\OtherService")

    def test_guardian_service_identity_is_separately_pinned_from_gateway(self):
        identity = GuardianServiceIdentity()
        self.assertEqual(identity.service_name, "XGPlatformGuardian")
        self.assertEqual(identity.account_name, r"NT SERVICE\XGPlatformGuardian")
        self.assertNotEqual(identity.service_name, SERVICE_NAME)
        with self.assertRaises(ServiceIdentityError):
            GuardianServiceIdentity(service_name=SERVICE_NAME, account_name=SERVICE_ACCOUNT)

    def test_guardian_service_identity_resolves_exact_guardian_account_and_checks_token(self):
        api = FakeIdentityApi()
        identity = GuardianServiceIdentity()
        self.assertEqual(identity.resolve_sid(api), SERVICE_SID)
        self.assertEqual(api.resolved_accounts, [GUARDIAN_SERVICE_ACCOUNT])
        identity.assert_process_is_service(4242, SERVICE_SID, api)
        self.assertEqual(api.checked, [(4242, SERVICE_SID)])

    def test_resolve_service_sid_uses_exact_virtual_account(self):
        api = FakeIdentityApi()
        self.assertEqual(ServiceIdentity().resolve_sid(api), SERVICE_SID)
        self.assertEqual(api.resolved_accounts, [SERVICE_ACCOUNT])

    def test_guardian_mutex_sddl_is_protected_and_uses_minimum_access(self):
        sddl = build_guardian_mutex_sddl(SERVICE_SID)
        expected_mask = f"0x{GUARDIAN_MUTEX_ACCESS:08X}"
        self.assertEqual(sddl, f"D:P(A;;{expected_mask};;;SY)(A;;{expected_mask};;;{SERVICE_SID})")
        self.assertNotIn("WD", sddl)
        self.assertNotIn("AU", sddl)
        self.assertNotIn("BA", sddl)

    def test_guardian_mutex_acl_accepts_exact_service_and_system_entries(self):
        entries = (
            (SYSTEM_SID, GUARDIAN_MUTEX_ACCESS, "ALLOW", 0),
            (SERVICE_SID, GUARDIAN_MUTEX_ACCESS, "ALLOW", 0),
        )
        self.assertEqual(validate_guardian_mutex_acl_entries(entries, SERVICE_SID),
                         frozenset({SYSTEM_SID, SERVICE_SID}))

    def test_guardian_mutex_acl_rejects_broad_extra_or_inherited_entries(self):
        base = [
            (SYSTEM_SID, GUARDIAN_MUTEX_ACCESS, "ALLOW", 0),
            (SERVICE_SID, GUARDIAN_MUTEX_ACCESS, "ALLOW", 0),
        ]
        invalid = [
            base + [("S-1-1-0", GUARDIAN_MUTEX_ACCESS, "ALLOW", 0)],
            [(SYSTEM_SID, 0x001F0001, "ALLOW", 0), base[1]],
            [(SYSTEM_SID, GUARDIAN_MUTEX_ACCESS, "ALLOW", 0x10), base[1]],
            [(SYSTEM_SID, GUARDIAN_MUTEX_ACCESS, "DENY", 0), base[1]],
            [base[0], base[0]],
            [base[0]],
        ]
        for entries in invalid:
            with self.subTest(entries=entries):
                with self.assertRaises(ServiceIdentityError):
                    validate_guardian_mutex_acl_entries(entries, SERVICE_SID)

    def test_guardian_mutex_acl_rejects_different_but_well_formed_service_sid(self):
        other_sid = "S-1-5-80-1-2-3-4-5"
        entries = (
            (SYSTEM_SID, GUARDIAN_MUTEX_ACCESS, "ALLOW", 0),
            (other_sid, GUARDIAN_MUTEX_ACCESS, "ALLOW", 0),
        )
        with self.assertRaises(ServiceIdentityError):
            validate_guardian_mutex_acl_entries(entries, SERVICE_SID)

    def test_guardian_mutex_owner_must_be_system_or_exact_service_sid(self):
        self.assertEqual(validate_guardian_mutex_owner_sid(SYSTEM_SID, SERVICE_SID), SYSTEM_SID)
        self.assertEqual(validate_guardian_mutex_owner_sid(SERVICE_SID, SERVICE_SID), SERVICE_SID)
        for owner in (BUILTIN_ADMINISTRATORS_SID, "S-1-1-0", "S-1-5-21-1-2-3-1001", None):
            with self.subTest(owner=owner), self.assertRaises(ServiceIdentityError):
                validate_guardian_mutex_owner_sid(owner, SERVICE_SID)
        with self.assertRaises(ServiceIdentityError):
            validate_guardian_mutex_owner_sid(SYSTEM_SID, "S-1-5-18")

    def test_guardian_mutex_sddl_rejects_non_service_sid(self):
        with self.assertRaises(ServiceIdentityError):
            build_guardian_mutex_sddl(SYSTEM_SID)

    def test_pipe_sddl_is_protected_and_allows_only_system_and_service_sid(self):
        sddl = build_pipe_sddl(SERVICE_SID)
        self.assertEqual(sddl, f"D:P(A;;GA;;;SY)(A;;GA;;;{SERVICE_SID})")
        self.assertNotIn("WD", sddl)
        self.assertNotIn("AU", sddl)

    def test_service_sid_derivation_matches_microsoft_ms_lsat_vector(self):
        # Microsoft MS-LSAT example: service name ALG.
        self.assertEqual(
            derive_service_sid_candidate("ALG"),
            "S-1-5-80-2387347252-3645287876-2469496166-3824418187-3586569773",
        )

    def test_pinned_guardian_and_gateway_candidates_are_distinct_and_case_insensitive(self):
        guardian = GuardianServiceIdentity().derive_sid_candidate()
        gateway = ServiceIdentity().derive_sid_candidate()
        self.assertEqual(guardian, derive_service_sid_candidate("xgplatformguardian"))
        self.assertEqual(gateway, derive_service_sid_candidate("xgplatformgateway"))
        self.assertNotEqual(guardian, gateway)
        self.assertTrue(guardian.startswith("S-1-5-80-"))

    def test_service_sid_derivation_rejects_ambiguous_or_unsafe_names(self):
        for name in ("", "XG\\Guardian", "XG/Guardian", "A" * 257, "name\x00", None, 7):
            with self.subTest(name=name), self.assertRaises(ServiceIdentityError):
                derive_service_sid_candidate(name)

    def test_invalid_or_non_service_sid_rejected(self):
        for sid in ("", "S-1-5-18", "S-1-5-80-1-2", "S-1-5-80-a-b-c-d-e", None):
            with self.subTest(sid=sid):
                with self.assertRaises(ServiceIdentityError):
                    validate_service_sid(sid)

    def test_gateway_peer_requires_exact_pid_and_service_sid(self):
        api = FakeIdentityApi()
        ServiceIdentity().assert_gateway_pipe_peer(4242, 4242, SERVICE_SID, api)
        self.assertEqual(api.checked, [(4242, SERVICE_SID)])

    def test_gateway_peer_wrong_pid_rejected_before_token_query(self):
        api = FakeIdentityApi()
        with self.assertRaises(ServiceIdentityError):
            ServiceIdentity().assert_gateway_pipe_peer(4243, 4242, SERVICE_SID, api)
        self.assertEqual(api.checked, [])

    def test_gateway_peer_without_service_sid_rejected(self):
        api = FakeIdentityApi(members={4242: False})
        with self.assertRaises(ServiceIdentityError):
            ServiceIdentity().assert_gateway_pipe_peer(4242, 4242, SERVICE_SID, api)

    def test_worker_peer_must_match_created_process_pid(self):
        ServiceIdentity.assert_worker_pipe_peer(5252, 5252)
        with self.assertRaises(ServiceIdentityError):
            ServiceIdentity.assert_worker_pipe_peer(5253, 5252)

    def test_invalid_pid_values_rejected(self):
        for actual, expected in ((0, 1), (-1, 1), (True, 1), (1, False), ("1", 1)):
            with self.subTest(actual=actual, expected=expected):
                with self.assertRaises(ServiceIdentityError):
                    assert_expected_peer_pid(actual, expected)

    def test_service_binary_acl_allows_only_system_and_administrators(self):
        expected = {SYSTEM_SID, BUILTIN_ADMINISTRATORS_SID}
        self.assertEqual(validate_service_binary_write_acl(expected), frozenset(expected))
        with self.assertRaises(ServiceIdentityError):
            validate_service_binary_write_acl(expected | {"S-1-1-0"})
        with self.assertRaises(ServiceIdentityError):
            validate_service_binary_write_acl({SYSTEM_SID})

    def test_service_binary_acl_adapter_failure_fails_closed(self):
        class FakeAcl:
            def get_write_principals(self, path):
                self.path = path
                return {SYSTEM_SID, BUILTIN_ADMINISTRATORS_SID}
        api = FakeAcl()
        assert_service_binary_acl("C:/protected/Gateway.exe", api)
        self.assertEqual(api.path, "C:/protected/Gateway.exe")
        class BrokenAcl:
            def get_write_principals(self, path):
                raise OSError("access denied")
        with self.assertRaises(ServiceIdentityError):
            assert_service_binary_acl("C:/protected/Gateway.exe", BrokenAcl())

    def test_adapter_returning_invalid_sid_fails_closed(self):
        with self.assertRaises(ServiceIdentityError):
            ServiceIdentity().resolve_sid(FakeIdentityApi(sid="S-1-5-18"))


if __name__ == "__main__":
    unittest.main()
