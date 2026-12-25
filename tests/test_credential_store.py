import threading
import unittest

from xg_platform.credential_store import (
    CredentialStoreDisabledError,
    DisabledCredentialStore,
    validate_credential_name,
    validate_secret_value,
)


class _ContractFakeStore:
    """Test-only in-memory backend; never used by production composition."""

    def __init__(self):
        self._items = {}
        self._lock = threading.RLock()

    def get(self, name):
        key = validate_credential_name(name)
        with self._lock:
            if key not in self._items:
                raise KeyError("credential not found")
            return self._items[key]

    def set(self, name, secret):
        key = validate_credential_name(name)
        value = validate_secret_value(secret)
        with self._lock:
            self._items[key] = value

    def delete(self, name):
        key = validate_credential_name(name)
        with self._lock:
            if key not in self._items:
                raise KeyError("credential not found")
            del self._items[key]


class CredentialStoreTests(unittest.TestCase):
    def test_default_store_is_fail_closed_for_all_operations(self):
        store = DisabledCredentialStore()
        with self.assertRaises(CredentialStoreDisabledError):
            store.get("openai")
        with self.assertRaises(CredentialStoreDisabledError):
            store.set("openai", "test-secret-value")
        with self.assertRaises(CredentialStoreDisabledError):
            store.delete("openai")

    def test_credential_names_accept_stable_logical_identifiers(self):
        for name in ("openai", "openai.api_key", "provider-1.primary_key",
                     "market_data.read_only"):
            self.assertEqual(validate_credential_name(name), name)

    def test_credential_names_reject_paths_controls_and_ambiguous_values(self):
        invalid = (
            "", "../openai", "openai/key", " openai", "openai ",
            ".openai", "openai.", "openai..key", "OPENAI", "瀵嗛挜",
            "openai\nkey", "a" * 97,
        )
        for name in invalid:
            with self.subTest(name=repr(name)):
                with self.assertRaises(ValueError):
                    validate_credential_name(name)

    def test_secret_values_are_bounded_and_never_echoed_in_errors(self):
        self.assertEqual(validate_secret_value("secret with spaces"), "secret with spaces")
        for secret in ("", "   ", "bad\x00secret", "x" * 16_385):
            with self.subTest(secret_length=len(secret)):
                with self.assertRaises(ValueError) as caught:
                    validate_secret_value(secret)
                if secret:
                    self.assertNotIn(secret, str(caught.exception))

    def test_contract_fake_supports_create_read_rotate_and_delete(self):
        store = _ContractFakeStore()
        store.set("openai.api_key", "first-test-secret")
        self.assertEqual(store.get("openai.api_key"), "first-test-secret")
        store.set("openai.api_key", "rotated-test-secret")
        self.assertEqual(store.get("openai.api_key"), "rotated-test-secret")
        store.delete("openai.api_key")
        with self.assertRaises(KeyError):
            store.get("openai.api_key")

    def test_contract_fake_rejects_invalid_name_and_secret(self):
        store = _ContractFakeStore()
        with self.assertRaises(ValueError):
            store.set("../escape", "test-secret")
        with self.assertRaises(ValueError):
            store.set("openai", "bad\x00secret")
        with self.assertRaises(KeyError):
            store.delete("missing")

    def test_contract_fake_concurrent_rotation_is_atomic(self):
        store = _ContractFakeStore()
        errors = []

        def write(index):
            try:
                store.set("openai.api_key", f"secret-{index}")
            except Exception as exc:
                errors.append(type(exc).__name__)

        threads = [threading.Thread(target=write, args=(i,)) for i in range(24)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertRegex(store.get("openai.api_key"), r"^secret-\d+$")


if __name__ == "__main__":
    unittest.main()


