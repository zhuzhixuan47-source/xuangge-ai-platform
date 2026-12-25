import io
import json
import tempfile
import time
import unittest
from pathlib import Path

from xg_platform.task_intake import TaskIntakeService
from xg_platform.task_intake_http import (
    ENDPOINT_PATH,
    SlidingWindowRateLimiter,
    TaskIntakeWSGIApp,
    load_keyring_from_environment,
)


SECRET = "offline-http-test-secret-at-least-32-bytes-long"


class TaskIntakeHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "intake.sqlite3"
        self.service = TaskIntakeService(self.db, keyring={"test-key": SECRET})
        self.app = TaskIntakeWSGIApp(self.service)
        self.nonce_counter = 0

    def tearDown(self):
        self.temp.cleanup()

    def request_parts(self, body=None):
        self.nonce_counter += 1
        payload = {
            "schema_version": "1",
            "task_id": f"http-{self.nonce_counter}",
            "task_type": "read_project",
            "message": "offline HTTP adapter test",
            "source": "make",
            "requested_at": "2026-12-18T12:00:00+08:00",
        }
        raw = body if body is not None else json.dumps(payload, separators=(",", ":")).encode()
        timestamp = str(int(time.time()))
        nonce = f"http_nonce_{self.nonce_counter:020d}"
        headers = {
            "HTTP_X_XG_KEY_ID": "test-key",
            "HTTP_X_XG_TIMESTAMP": timestamp,
            "HTTP_X_XG_NONCE": nonce,
            "HTTP_X_XG_SIGNATURE": self.service.signature(SECRET, timestamp, nonce, raw),
        }
        return raw, headers

    def call_app(self, *, app=None, body=None, updates=None, headers=None):
        raw, signed = self.request_parts(body)
        env = {
            "REQUEST_METHOD": "POST",
            "PATH_INFO": ENDPOINT_PATH,
            "REMOTE_ADDR": "127.0.0.1",
            "CONTENT_TYPE": "application/json",
            "CONTENT_LENGTH": str(len(raw)),
            "wsgi.input": io.BytesIO(raw),
            **signed,
        }
        if headers:
            env.update(headers)
        if updates:
            env.update(updates)
        captured = {}

        def start_response(status, response_headers):
            captured["status"] = status
            captured["headers"] = dict(response_headers)

        response = b"".join((app or self.app)(env, start_response))
        captured["body"] = json.loads(response.decode("utf-8")) if response else None
        return captured

    def test_valid_request_is_accepted_for_review_only(self):
        result = self.call_app()
        self.assertTrue(result["status"].startswith("202 "))
        self.assertEqual(result["body"]["status"], "accepted_for_review")
        self.assertFalse(result["body"]["execution_started"])
        self.assertEqual(result["headers"]["Cache-Control"], "no-store")

    def test_authenticated_invalid_request_nonce_replay_is_blocked_through_wsgi(self):
        raw, signed = self.request_parts(
            b'{"schema_version":"1","task_id":"bad-http","task_type":"run_shell",'
            b'"message":"invalid","source":"make","requested_at":"2026-12-18T12:00:00+08:00"}'
        )
        first = self.call_app(body=raw, headers=signed)
        second = self.call_app(body=raw, headers=signed)
        self.assertTrue(first["status"].startswith("422 "))
        self.assertTrue(second["status"].startswith("409 "))
        self.assertEqual(second["body"]["reason"], "replayed_nonce")

    def test_wrong_path_is_404(self):
        result = self.call_app(updates={"PATH_INFO": "/other"})
        self.assertTrue(result["status"].startswith("404 "))

    def test_non_post_is_405_and_declares_allow(self):
        result = self.call_app(updates={"REQUEST_METHOD": "GET"})
        self.assertTrue(result["status"].startswith("405 "))
        self.assertEqual(result["headers"]["Allow"], "POST")

    def test_peer_allowlist_ignores_forwarded_headers(self):
        result = self.call_app(updates={"REMOTE_ADDR": "10.0.0.9", "HTTP_X_FORWARDED_FOR": "127.0.0.1"})
        self.assertTrue(result["status"].startswith("403 "))

    def test_invalid_remote_address_is_denied(self):
        result = self.call_app(updates={"REMOTE_ADDR": "unknown"})
        self.assertTrue(result["status"].startswith("403 "))

    def test_non_json_content_type_is_415(self):
        result = self.call_app(updates={"CONTENT_TYPE": "text/plain"})
        self.assertTrue(result["status"].startswith("415 "))

    def test_utf8_json_content_type_is_accepted(self):
        result = self.call_app(updates={"CONTENT_TYPE": "application/json; charset=utf-8"})
        self.assertTrue(result["status"].startswith("202 "))

    def test_missing_content_length_is_411(self):
        result = self.call_app(updates={"CONTENT_LENGTH": ""})
        self.assertTrue(result["status"].startswith("411 "))

    def test_invalid_content_length_is_400(self):
        result = self.call_app(updates={"CONTENT_LENGTH": "-1"})
        self.assertTrue(result["status"].startswith("400 "))

    def test_oversized_content_length_is_rejected_before_body_read(self):
        class Unreadable:
            def read(self, _length):
                raise AssertionError("oversized body must not be read")
        result = self.call_app(body=b"x" * 16385, updates={"wsgi.input": Unreadable()})
        self.assertTrue(result["status"].startswith("413 "))

    def test_transfer_encoding_is_rejected(self):
        result = self.call_app(updates={"HTTP_TRANSFER_ENCODING": "chunked"})
        self.assertTrue(result["status"].startswith("400 "))

    def test_non_identity_content_encoding_is_rejected(self):
        result = self.call_app(updates={"HTTP_CONTENT_ENCODING": "gzip"})
        self.assertTrue(result["status"].startswith("400 "))

    def test_incomplete_body_is_rejected(self):
        result = self.call_app(body=b"{}", updates={"CONTENT_LENGTH": "3"})
        self.assertTrue(result["status"].startswith("400 "))

    def test_missing_authentication_is_rejected_by_service(self):
        result = self.call_app(headers={
            "HTTP_X_XG_KEY_ID": "", "HTTP_X_XG_TIMESTAMP": "",
            "HTTP_X_XG_NONCE": "", "HTTP_X_XG_SIGNATURE": "",
        })
        self.assertTrue(result["status"].startswith("401 "))

    def test_unexpected_service_failure_returns_generic_503(self):
        class BrokenService:
            def submit(self, _body, _headers):
                raise RuntimeError("must-not-leak-this-detail")
        app = TaskIntakeWSGIApp(BrokenService())
        result = self.call_app(app=app)
        self.assertTrue(result["status"].startswith("503 "))
        self.assertEqual(result["body"]["reason"], "intake_service_unavailable")
        self.assertNotIn("must-not-leak-this-detail", json.dumps(result["body"]))

    def test_rate_limit_applies_to_peer(self):
        limiter = SlidingWindowRateLimiter(max_requests=1, window_seconds=60)
        app = TaskIntakeWSGIApp(self.service, rate_limiter=limiter)
        first = self.call_app(app=app)
        second = self.call_app(app=app)
        self.assertTrue(first["status"].startswith("202 "))
        self.assertTrue(second["status"].startswith("429 "))

    def test_rate_limiter_rejects_new_clients_when_capacity_is_full(self):
        limiter = SlidingWindowRateLimiter(max_requests=1, max_clients=1, clock=lambda: 10.0)
        self.assertTrue(limiter.allow("127.0.0.1"))
        self.assertFalse(limiter.allow("192.0.2.1"))

    def test_rate_limiter_expires_old_window(self):
        now = [10.0]
        limiter = SlidingWindowRateLimiter(max_requests=1, window_seconds=5, clock=lambda: now[0])
        self.assertTrue(limiter.allow("127.0.0.1"))
        self.assertFalse(limiter.allow("127.0.0.1"))
        now[0] = 16.0
        self.assertTrue(limiter.allow("127.0.0.1"))

    def test_environment_keyring_loads_multiple_rotation_keys(self):
        env = {
            "XG_TASK_INTAKE_KEY_IDS": "old-key,new_key",
            "XG_TASK_INTAKE_HMAC_KEY_old-key": "a" * 32,
            "XG_TASK_INTAKE_HMAC_KEY_new_key": "b" * 40,
        }
        self.assertEqual(set(load_keyring_from_environment(env)), {"old-key", "new_key"})

    def test_environment_keyring_requires_key_ids(self):
        with self.assertRaises(RuntimeError):
            load_keyring_from_environment({})

    def test_environment_keyring_rejects_duplicate_ids(self):
        with self.assertRaises(RuntimeError):
            load_keyring_from_environment({"XG_TASK_INTAKE_KEY_IDS": "one,one"})

    def test_environment_keyring_rejects_invalid_id(self):
        with self.assertRaises(RuntimeError):
            load_keyring_from_environment({"XG_TASK_INTAKE_KEY_IDS": "bad.key"})

    def test_environment_keyring_rejects_short_secret_without_echoing_it(self):
        secret = "short-secret"
        with self.assertRaises(RuntimeError) as caught:
            load_keyring_from_environment({
                "XG_TASK_INTAKE_KEY_IDS": "one",
                "XG_TASK_INTAKE_HMAC_KEY_one": secret,
            })
        self.assertNotIn(secret, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
