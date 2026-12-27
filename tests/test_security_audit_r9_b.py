"""安全审计 R9 B 路回归：local_model_utility 崩溃/注入/围栏/脱敏。"""
from __future__ import annotations

import ast
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.local_assistant import redact_secrets  # noqa: E402
from xg_platform.local_model_utility import (  # noqa: E402
    LocalModelUtilityError, ModelUsageStore, ollama_health_check,
    run_model_template)


def _chat_body(text):
    return json.dumps({
        "model": "llama3.1",
        "choices": [{"message": {"role": "assistant",
                                 "content": text}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 3},
    }, ensure_ascii=False)


def _models_body(names):
    return json.dumps({
        "object": "list",
        "data": [{"id": name, "object": "model"}
                 for name in names]})


class MockCrashTests(unittest.TestCase):
    def test_deep_expression_does_not_crash(self):
        reply = run_model_template(
            "code-explain", "x = " + "1+" * 4000 + "1")
        self.assertEqual(reply.source, "mock_fallback")
        self.assertIn("未执行", reply.text)

    def test_memory_error_converted_to_parse_failure(self):
        with mock.patch.object(
                ast, "parse", side_effect=MemoryError("boom")):
            reply = run_model_template(
                "code-explain", "def run():\n    pass\n")
        self.assertIn("解析失败", reply.text)
        self.assertIn("MemoryError", reply.text)

    def test_degraded_path_memory_error_not_crash(self):
        def transport(*args):
            raise ConnectionError("refused")

        with mock.patch.object(
                ast, "parse", side_effect=RecursionError("deep")):
            reply = run_model_template(
                "code-explain", "x = 1", enable_local=True,
                transport=transport)
        self.assertTrue(reply.degraded)
        self.assertIn("解析失败", reply.text)


class LabelToneInjectionTests(unittest.TestCase):
    def test_labels_redacted_and_in_delimited_json(self):
        prompts = []

        def transport(method, url, headers, body, timeout):
            payload = json.loads(body)
            prompts.append(payload["messages"][-1]["content"])
            return 200, _chat_body("[已脱敏]")

        reply = run_model_template(
            "classify", "这是一个任务",
            labels=["password is hunter2secret", "其他"],
            enable_local=True, transport=transport)
        self.assertTrue(prompts)
        self.assertNotIn("hunter2secret", prompts[0])
        self.assertIn("candidate_labels", prompts[0])
        self.assertNotIn("hunter2secret", reply.text)

    def test_tone_redacted_and_in_delimited_json(self):
        prompts = []

        def transport(method, url, headers, body, timeout):
            payload = json.loads(body)
            prompts.append(payload["messages"][-1]["content"])
            return 200, _chat_body("改写结果")

        run_model_template(
            "rewrite", "原文", tone="api_key=abcdef123456",
            enable_local=True, transport=transport)
        self.assertNotIn("abcdef123456", prompts[0])
        self.assertIn("target_tone", prompts[0])

    def test_mock_classify_secret_label_not_echoed(self):
        reply = run_model_template(
            "classify", "随便聊聊",
            labels=["password is hunter2secret", "其他"])
        self.assertNotIn("hunter2secret", reply.text)

    def test_unclassified_annotated(self):
        reply = run_model_template(
            "classify", "随便聊聊", labels=["任务", "问题"])
        self.assertEqual(reply.label, "未分类")
        self.assertIn("候选外，未分类", reply.text)

    def test_overlong_label_tone_rejected_early(self):
        with self.assertRaises(LocalModelUtilityError):
            run_model_template(
                "classify", "文本", labels=["x" * 500, "其他"])
        with self.assertRaises(LocalModelUtilityError):
            run_model_template(
                "rewrite", "文本", tone="x" * 500)


class UsageStoreFenceTests(unittest.TestCase):
    def test_parent_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "real"
            real.mkdir()
            link = root / "link"
            try:
                link.symlink_to(real, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("symlink unavailable")
            with self.assertRaises(LocalModelUtilityError):
                ModelUsageStore(link / "usage.sqlite3")

    def test_foreign_db_refused_no_table_added(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "other.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE business (x INTEGER)")
                db.commit()
            with self.assertRaises(LocalModelUtilityError):
                ModelUsageStore(path)
            with closing(sqlite3.connect(path)) as db:
                tables = {r[0] for r in db.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table'")}
            self.assertEqual(tables, {"business"})

    def test_schema_fingerprint_mismatch_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "usage.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                db.execute(
                    "CREATE TABLE model_usage (id INTEGER, "
                    "raw_text TEXT)")
                db.commit()
            with self.assertRaises(LocalModelUtilityError):
                ModelUsageStore(path)

    def test_non_db_file_error_not_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "usage.sqlite3"
            path.write_bytes(b"not a database" * 16)
            with self.assertRaises(LocalModelUtilityError):
                ModelUsageStore(path)
            with self.assertRaises(LocalModelUtilityError):
                ModelUsageStore(path, read_only=True)

    def test_stats_readonly_does_not_create(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub" / "usage.sqlite3"
            stats = ModelUsageStore(path, read_only=True).stats()
            self.assertEqual(stats["total"], 0)
            self.assertFalse(path.exists())
            self.assertFalse(path.parent.exists())

    def test_record_failure_keeps_reply(self):
        class BrokenStore:
            def record(self, **kwargs):
                raise RuntimeError("disk full")

        reply = run_model_template(
            "summarize", "第一行内容", store=BrokenStore())
        self.assertIn("第一行内容", reply.text)
        self.assertIsNone(reply.record_id)
        self.assertEqual(reply.record_error, "RuntimeError")


class RedactAndHealthTests(unittest.TestCase):
    def test_redact_password_is_and_auth_schemes(self):
        self.assertNotIn(
            "hunter2secret",
            redact_secrets("password is hunter2secret"))
        self.assertNotIn(
            "dXNlcjpwYXNz",
            redact_secrets("Authorization: Basic dXNlcjpwYXNz"))
        self.assertNotIn(
            "abc123def456",
            redact_secrets("Authorization: Digest abc123def456"))
        self.assertNotIn(
            "abcdef123456",
            redact_secrets("api_key is abcdef123456"))

    def test_health_reachable_but_not_in_path_wording(self):
        def transport(*args):
            return 200, _models_body(["llama3.1"])

        report = ollama_health_check(
            enable_local=True, transport=transport,
            which=lambda _n: None)
        self.assertEqual(report["verdict"], "not_installed")
        self.assertTrue(any("回环服务可达" in tip
                            for tip in report["guidance"]))
        self.assertFalse(any("ollama.com" in tip
                             for tip in report["guidance"]))

    def test_cli_usage_corrupt_db_exit_2_no_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "usage.sqlite3"
            path.write_bytes(b"not a database" * 16)
            result = subprocess.run(
                [sys.executable, str(ROOT / "tools" / "model.py"),
                 "ollama-usage", "--usage-db", str(path)],
                cwd=ROOT, capture_output=True, encoding="utf-8",
                timeout=120)
            self.assertEqual(result.returncode, 2)
            self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
