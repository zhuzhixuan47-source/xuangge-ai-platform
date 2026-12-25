import json
import tempfile
import unittest
import sqlite3
from contextlib import closing
from pathlib import Path

from xg_platform.task_intake import TaskIntakeService


SECRET = "test-only-secret-that-is-at-least-32-bytes-long"


class TaskIntakeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "intake.sqlite3"
        self.service = TaskIntakeService(self.db, keyring={"make-test": SECRET})
        self.now = 1_800_000_000
        self.nonce_counter = 0

    def tearDown(self):
        self.temp.cleanup()

    def request(self, **overrides):
        self.nonce_counter += 1
        payload = {
            "schema_version": "1",
            "task_id": "make-req-001",
            "task_type": "read_project",
            "message": "请检查项目状态",
            "source": "make",
            "requested_at": "2026-12-18T12:00:00+08:00",
        }
        payload.update(overrides)
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        timestamp = str(self.now)
        nonce = f"nonce_{self.nonce_counter:020d}"
        headers = {
            "X-XG-Key-Id": "make-test",
            "X-XG-Timestamp": timestamp,
            "X-XG-Nonce": nonce,
            "X-XG-Signature": self.service.signature(SECRET, timestamp, nonce, raw),
        }
        return raw, headers

    def test_valid_proposal_persisted_for_review_only(self):
        raw, headers = self.request()
        result = self.service.submit(raw, headers, now=self.now)
        self.assertEqual(result["http_status"], 202)
        self.assertEqual(result["status"], "accepted_for_review")
        self.assertFalse(result["execution_started"])
        with closing(sqlite3.connect(self.db)) as db:
            row = db.execute("SELECT status FROM task_proposals").fetchone()
        self.assertEqual(row[0], "accepted_for_review")

    def test_invalid_signature_rejected(self):
        raw, headers = self.request()
        headers["X-XG-Signature"] = "sha256=" + "0" * 64
        self.assertEqual(self.service.submit(raw, headers, now=self.now)["http_status"], 401)

    def test_expired_timestamp_rejected(self):
        raw, headers = self.request()
        self.assertEqual(self.service.submit(raw, headers, now=self.now + 301)["reason"], "timestamp_out_of_window")

    def test_replayed_nonce_rejected(self):
        raw, headers = self.request()
        self.service.submit(raw, headers, now=self.now)
        self.assertEqual(self.service.submit(raw, headers, now=self.now)["reason"], "replayed_nonce")

    def test_same_task_id_and_payload_is_duplicate(self):
        raw, headers = self.request()
        self.service.submit(raw, headers, now=self.now)
        raw2, headers2 = self.request()
        self.assertEqual(raw2, raw)
        self.assertEqual(self.service.submit(raw2, headers2, now=self.now)["status"], "duplicate")

    def test_same_semantic_payload_with_different_json_format_is_duplicate(self):
        raw, headers = self.request()
        self.service.submit(raw, headers, now=self.now)
        payload = json.loads(raw)
        raw2 = json.dumps(payload, ensure_ascii=False, indent=2).encode()
        self.nonce_counter += 1
        timestamp = str(self.now)
        nonce = f"nonce_{self.nonce_counter:020d}"
        headers2 = {
            "X-XG-Key-Id": "make-test", "X-XG-Timestamp": timestamp,
            "X-XG-Nonce": nonce,
            "X-XG-Signature": self.service.signature(SECRET, timestamp, nonce, raw2),
        }
        self.assertEqual(self.service.submit(raw2, headers2, now=self.now)["status"], "duplicate")

    def test_same_task_id_different_payload_is_conflict(self):
        raw, headers = self.request()
        self.service.submit(raw, headers, now=self.now)
        raw2, headers2 = self.request(message="不同内容")
        result = self.service.submit(raw2, headers2, now=self.now)
        self.assertEqual(result["http_status"], 409)
        self.assertEqual(result["reason"], "task_id_payload_conflict")

    def test_unknown_task_type_rejected(self):
        raw, headers = self.request(task_type="run_shell")
        self.assertEqual(self.service.submit(raw, headers, now=self.now)["http_status"], 422)

    def test_authenticated_invalid_request_consumes_nonce_and_cannot_be_replayed(self):
        raw, headers = self.request(task_type="run_shell")
        first = self.service.submit(raw, headers, now=self.now)
        second = self.service.submit(raw, headers, now=self.now)
        self.assertEqual(first["http_status"], 422)
        self.assertEqual(second["http_status"], 409)
        self.assertEqual(second["reason"], "replayed_nonce")
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM intake_nonces").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM intake_audit").fetchone()[0], 1)

    def test_authenticated_invalid_json_consumes_nonce(self):
        raw=b'{"broken":'; self.nonce_counter += 1
        timestamp=str(self.now); nonce=f"nonce_{self.nonce_counter:020d}"
        headers={"X-XG-Key-Id":"make-test","X-XG-Timestamp":timestamp,"X-XG-Nonce":nonce,
                 "X-XG-Signature":self.service.signature(SECRET,timestamp,nonce,raw)}
        self.assertEqual(self.service.submit(raw,headers,now=self.now)["http_status"],400)
        self.assertEqual(self.service.submit(raw,headers,now=self.now)["reason"],"replayed_nonce")

    def test_missing_field_rejected(self):
        raw, headers = self.request()
        payload = json.loads(raw)
        del payload["source"]
        raw = json.dumps(payload).encode()
        headers["X-XG-Signature"] = self.service.signature(SECRET, headers["X-XG-Timestamp"], headers["X-XG-Nonce"], raw)
        self.assertEqual(self.service.submit(raw, headers, now=self.now)["reason"], "schema_mismatch")
        with closing(sqlite3.connect(self.db)) as db:
            audit = db.execute("SELECT auth_result, validation_result, outcome FROM intake_audit").fetchone()
        self.assertEqual(audit, ("authenticated", "rejected", "schema_mismatch"))

    def test_restart_preserves_idempotency(self):
        raw, headers = self.request()
        self.service.submit(raw, headers, now=self.now)
        restarted = TaskIntakeService(self.db, keyring={"make-test": SECRET})
        raw2, headers2 = self.request()
        self.assertEqual(restarted.submit(raw2, headers2, now=self.now)["status"], "duplicate")


if __name__ == "__main__":
    unittest.main()
