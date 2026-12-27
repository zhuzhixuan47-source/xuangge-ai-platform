"""本地模型实用化测试（v1.1 第二轮）：体检/模板/用量反馈。

全部注入假 transport / 假 which，绝不发真实请求（回环也不发）、
不自动安装、不下载。
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.local_model_utility import (  # noqa: E402
    LocalModelUtilityError, ModelUsageStore, local_model_utility_probe,
    ollama_health_check, run_model_template, template_catalog)


def _chat_body(text, model="llama3.1"):
    return json.dumps({
        "model": model,
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant",
                                 "content": text}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 3},
    }, ensure_ascii=False)


def _models_body(names):
    return json.dumps({
        "object": "list",
        "data": [{"id": name, "object": "model"} for name in names],
    })


class HealthCheckTests(unittest.TestCase):
    def test_not_installed_guidance_no_contact(self):
        calls = []

        def transport(*args):
            calls.append(args)
            return 200, _models_body(["llama3.1"])

        report = ollama_health_check(
            transport=transport, which=lambda _n: None)
        self.assertEqual(report["verdict"], "not_installed")
        self.assertIsNone(report["reachable"])
        self.assertEqual(calls, [])  # 默认连回环也不连
        self.assertTrue(any("ollama.com" in tip
                            for tip in report["guidance"]))
        self.assertTrue(any("不会自动安装" in tip
                            for tip in report["guidance"]))

    def test_installed_not_enabled(self):
        report = ollama_health_check(
            which=lambda _n: "/usr/local/bin/ollama")
        self.assertEqual(report["verdict"], "installed_not_enabled")
        self.assertTrue(report["installed"])
        self.assertIsNone(report["model_available"])

    def test_ready_with_fake_transport(self):
        def transport(method, url, headers, body, timeout):
            self.assertEqual(method, "GET")
            self.assertIn("127.0.0.1:11434", url)
            return 200, _models_body(["llama3.1:latest", "qwen2"])

        report = ollama_health_check(
            enable_local=True, transport=transport,
            which=lambda _n: "C:\\ollama\\ollama.exe")
        self.assertEqual(report["verdict"], "ready")
        self.assertTrue(report["ready"])
        self.assertFalse(report["degraded_to_mock"])

    def test_model_missing_guidance_lists_local(self):
        def transport(*args):
            return 200, _models_body(["qwen2"])

        report = ollama_health_check(
            enable_local=True, transport=transport,
            which=lambda _n: "/bin/ollama")
        self.assertEqual(report["verdict"], "model_missing")
        self.assertTrue(any("ollama pull llama3.1" in tip
                            for tip in report["guidance"]))
        self.assertTrue(any("qwen2" in tip
                            for tip in report["guidance"]))

    def test_unreachable_guidance(self):
        def transport(*args):
            raise ConnectionError("refused")

        report = ollama_health_check(
            enable_local=True, transport=transport,
            which=lambda _n: "/bin/ollama")
        self.assertEqual(report["verdict"], "unreachable")
        self.assertTrue(any("ollama serve" in tip
                            for tip in report["guidance"]))


class TemplateTests(unittest.TestCase):
    def test_catalog_four_templates(self):
        self.assertEqual(
            [item["id"] for item in template_catalog()],
            ["summarize", "rewrite", "classify", "code-explain"])

    def test_mock_templates_label_source(self):
        summary = run_model_template("summarize", "第一行\n第二行")
        self.assertEqual(summary.source, "mock_fallback")
        self.assertIn("Mock", summary.source_label)
        rewrite = run_model_template(
            "rewrite", "原文内容", tone="正式")
        self.assertIn("原文内容", rewrite.text)
        self.assertIn("无法真改写", rewrite.text)
        classify = run_model_template(
            "classify", "这是一个任务", labels="任务,其他")
        self.assertEqual(classify.label, "任务")
        code = run_model_template(
            "code-explain", "import os\n\ndef run():\n    pass\n")
        self.assertIn("run", code.text)
        self.assertIn("os", code.text)
        self.assertIn("未执行", code.text)

    def test_mock_classify_no_hit_and_code_syntax_error(self):
        reply = run_model_template(
            "classify", "随便聊聊", labels=["任务", "问题"])
        self.assertEqual(reply.label, "未分类")
        bad = run_model_template("code-explain", "def broken(:")
        self.assertIn("解析失败", bad.text)

    def test_real_model_path_and_label_validation(self):
        def transport(method, url, headers, body, timeout):
            return 200, _chat_body("任务")

        reply = run_model_template(
            "classify", "做个巡检", labels=["任务", "其他"],
            enable_local=True, transport=transport)
        self.assertEqual(reply.source, "ollama_local")
        self.assertEqual(reply.label, "任务")
        self.assertFalse(reply.degraded)

        def bad_label(*args):
            return 200, _chat_body("不在候选里")

        fallback = run_model_template(
            "classify", "做个巡检", labels=["任务", "其他"],
            enable_local=True, transport=bad_label)
        self.assertEqual(fallback.source, "mock_fallback")
        self.assertIn("降级", fallback.reason)

    def test_transport_failure_falls_back(self):
        def transport(*args):
            raise ConnectionError("refused")

        reply = run_model_template(
            "summarize", "一些文本", enable_local=True,
            transport=transport)
        self.assertTrue(reply.degraded)
        self.assertIn("ProviderCallError", reply.reason)

    def test_invalid_params_rejected(self):
        with self.assertRaises(LocalModelUtilityError):
            run_model_template("nope", "文本")
        with self.assertRaises(LocalModelUtilityError):
            run_model_template("classify", "文本", labels=["只有一个"])
        with self.assertRaises(LocalModelUtilityError):
            run_model_template("classify", "文本",
                               labels=["任务", "任务"])
        with self.assertRaises(ValueError):
            run_model_template("summarize", "   ")
        with self.assertRaises(ValueError):
            run_model_template("summarize", "x" * 70_000)


class UsageStoreTests(unittest.TestCase):
    def test_record_feedback_stats_no_raw_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ModelUsageStore(Path(tmp) / "usage.sqlite3")
            self.assertEqual(store.stats()["total"], 0)
            self.assertIsNone(store.stats()["avg_rating"])
            reply = run_model_template(
                "summarize", "秘密原文不要入库", store=store)
            self.assertEqual(reply.record_id, 1)
            store.feedback(1, 5, note="api_key=sk-1234567890abcdef 好")
            stats = store.stats()
            self.assertEqual(stats["total"], 1)
            self.assertEqual(stats["by_template"], {"summarize": 1})
            self.assertEqual(stats["degraded_rate"], 1.0)
            self.assertEqual(stats["avg_rating"], 5.0)
            with closing(sqlite3.connect(
                    str(Path(tmp) / "usage.sqlite3"))) as conn:
                rows = conn.execute(
                    "SELECT feedback_note FROM model_usage").fetchall()
            self.assertNotIn("sk-1234567890abcdef", rows[0][0])
            # 原文不入库：整库文本不含输入原文
            raw = (Path(tmp) / "usage.sqlite3").read_bytes()
            self.assertNotIn("秘密原文不要入库".encode(), raw)

    def test_feedback_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ModelUsageStore(Path(tmp) / "usage.sqlite3")
            with self.assertRaises(LocalModelUtilityError):
                store.feedback(99, 5)
            store.record(template="rewrite", source="mock_fallback",
                         model="llama3.1", degraded=True,
                         input_chars=3, output_chars=4, latency_ms=1)
            with self.assertRaises(LocalModelUtilityError):
                store.feedback(1, 6)
            with self.assertRaises(LocalModelUtilityError):
                store.record(template="nope", source="mock_fallback",
                             model="m", degraded=True, input_chars=0,
                             output_chars=0, latency_ms=0)

    def test_probe(self):
        self.assertIn("体检", local_model_utility_probe())


class CliTests(unittest.TestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "model.py"), *args],
            capture_output=True, text=True, encoding="utf-8",
            cwd=str(ROOT), timeout=60)

    def test_cli_doctor_template_usage_feedback(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "usage.sqlite3")
            doctor = self._run("ollama-doctor", "--json")
            self.assertIn(doctor.returncode, (0, 3))
            payload = json.loads(doctor.stdout)
            self.assertIn("guidance", payload)
            template = self._run(
                "ollama-template", "--template", "classify",
                "--text", "这是一个任务", "--labels", "任务,其他",
                "--usage-db", db, "--json")
            self.assertEqual(template.returncode, 3)  # Mock 降级
            reply = json.loads(template.stdout)
            self.assertEqual(reply["label"], "任务")
            self.assertEqual(reply["record_id"], 1)
            feedback = self._run(
                "ollama-feedback", "--id", "1", "--rating", "4",
                "--usage-db", db)
            self.assertEqual(feedback.returncode, 0, feedback.stderr)
            usage = self._run("ollama-usage", "--usage-db", db,
                              "--json")
            self.assertEqual(usage.returncode, 0, usage.stderr)
            stats = json.loads(usage.stdout)
            self.assertEqual(stats["total"], 1)
            self.assertEqual(stats["avg_rating"], 4.0)
            bad = self._run("ollama-feedback", "--id", "1",
                            "--rating", "9", "--usage-db", db)
            self.assertEqual(bad.returncode, 2)


if __name__ == "__main__":
    unittest.main()
