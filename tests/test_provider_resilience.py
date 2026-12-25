import unittest

from xg_platform.provider_resilience import (
    FailureKind, classify_provider_failure,
)


class ProviderResilienceTests(unittest.TestCase):
    def test_authentication_errors_are_not_retryable(self):
        result = classify_provider_failure(status_code=401)
        self.assertEqual(result.kind, FailureKind.AUTHENTICATION)
        self.assertFalse(result.retryable_in_principle)
        self.assertFalse(result.retry_allowed_now)
        self.assertEqual(result.attempts_allowed, 1)

    def test_rate_limit_is_classified_but_not_retried(self):
        result = classify_provider_failure(status_code=429)
        self.assertEqual(result.kind, FailureKind.RATE_LIMIT)
        self.assertTrue(result.retryable_in_principle)
        self.assertFalse(result.retry_allowed_now)

    def test_server_and_timeout_failures_do_not_trigger_retry(self):
        server = classify_provider_failure(status_code=503)
        timeout = classify_provider_failure(exception_type="ReadTimeout")
        self.assertEqual(server.kind, FailureKind.SERVER)
        self.assertEqual(timeout.kind, FailureKind.TIMEOUT)
        self.assertFalse(server.retry_allowed_now)
        self.assertFalse(timeout.retry_allowed_now)

    def test_client_errors_are_not_retryable(self):
        result = classify_provider_failure(status_code=400)
        self.assertEqual(result.kind, FailureKind.INVALID_REQUEST)
        self.assertFalse(result.retryable_in_principle)

    def test_unknown_failure_fails_closed(self):
        result = classify_provider_failure(exception_type="SomethingUnexpected")
        self.assertEqual(result.kind, FailureKind.UNKNOWN)
        self.assertFalse(result.retry_allowed_now)


if __name__ == "__main__":
    unittest.main()
