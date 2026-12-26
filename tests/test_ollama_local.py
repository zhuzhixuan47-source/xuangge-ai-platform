"""Ollama 本地模型接入测试（v0.3）：回环校验/默认禁用/Mock/降级。

全部注入 Mock transport，绝不发真实请求（回环也不发）。
"""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.model_routing import load_model_config  # noqa: E402
from xg_platform.ollama_local import (  # noqa: E402
    OLLAMA_BASE_URL, LocalModelPlanner, OllamaConfig, OllamaLocalProvider,
    build_local_planner, ollama_status_report, validate_ollama_base_url)
from xg_platform.openai_compatible_provider import (  # noqa: E402
    ProviderCallError, ProviderNotEnabledError)


def _chat_body(text, model="llama3.1"):
    return json.dumps({
        "model": model,
        "choices": [{"message": {"role": "assistant", "content": text}}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7},
    }, ensure_ascii=False)


def _plan_text():
    return json.dumps({
        "goal": "巡检项目",
        "steps": ["查看目录结构", "汇总关键文件"],
        "acceptance_criteria": ["目录清单非空"],
        "risks": ["无"],
    }, ensure_ascii=False)


class LoopbackValidationTests(unittest.TestCase):
    def test_only_exact_loopback_endpoint_allowed(self):
        self.assertEqual(
            validate_ollama_base_url(OLLAMA_BASE_URL), OLLAMA_BASE_URL)
        self.assertEqual(
            validate_ollama_base_url(OLLAMA_BASE_URL + "/"),
            OLLAMA_BASE_URL)
        for bad in (
                "http://localhost:11434/v1",
                "http://[::1]:11434/v1",
                "http://0.0.0.0:11434/v1",
                "http://192.168.1.10:11434/v1",
                "http://127.0.0.1:11435/v1",
                "http://127.0.0.1/v1",
                "https://127.0.0.1:11434/v1",
                "http://127.0.0.1:11434",
                "http://127.0.0.1:11434/v1?x=1",
                "http://user@127.0.0.1:11434/v1",
                "http://api.meta.ai/v1",
                "", None, 11434):
            with self.assertRaises(ValueError, msg=repr(bad)):
                validate_ollama_base_url(bad)

    def test_config_bounds(self):
        with self.assertRaises(ValueError):
            OllamaConfig(base_url="http://192.168.0.2:11434/v1")
        with self.assertRaises(ValueError):
            OllamaConfig(transport_enabled="yes")
        with self.assertRaises(ValueError):
            OllamaConfig(timeout_seconds=0)
        with self.assertRaises(ValueError):
            OllamaConfig(max_output_tokens=0)
        with self.assertRaises(ValueError):
            OllamaConfig(model="bad\nmodel")

    def test_from_profile_stays_disabled_by_default(self):
        profile = load_model_config().provider("ollama")
        config = OllamaConfig.from_profile(profile)
        self.assertFalse(config.transport_enabled)
        self.assertEqual(config.base_url, OLLAMA_BASE_URL)
        meta = load_model_config().provider("meta")
        with self.assertRaises(ValueError):
            OllamaConfig.from_profile(meta)


class DisabledByDefaultTests(unittest.TestCase):
    def test_generate_never_contacts_transport_when_disabled(self):
        calls = []

        def transport(*args):
            calls.append(args)
            return 200, _chat_body("hi")

        provider = OllamaLocalProvider(transport=transport)
        with self.assertRaises(ProviderNotEnabledError):
            provider.generate("你好")
        self.assertEqual(calls, [])

    def test_probe_disabled_does_not_connect_and_degrades(self):
        calls = []
        report = ollama_status_report(
            transport=lambda *a: calls.append(a) or (200, "{}"))
        self.assertEqual(calls, [])
        self.assertFalse(report["transport_enabled"])
        self.assertIsNone(report["probe"]["reachable"])
        self.assertTrue(report["probe"]["degraded_to_mock"])

    def test_planner_disabled_falls_back_to_mock(self):
        calls = []
        planner = build_local_planner(
            transport=lambda *a: calls.append(a) or (200, "{}"))
        nodes = planner.decompose(
            goal="查看项目结构", tool_id="project.list_directory",
            arguments={})
        self.assertEqual(calls, [])
        self.assertEqual(planner.last_source, "mock_fallback")
        self.assertEqual(
            [n.node_id for n in nodes], ["execute", "summarize", "audit"])
        self.assertEqual(nodes[0].tool_id, "project.list_directory")


class MockTransportTests(unittest.TestCase):
    def _provider(self, transport, **kwargs):
        return OllamaLocalProvider(
            config=OllamaConfig(transport_enabled=True, **kwargs),
            transport=transport)

    def test_generate_parses_chat_completion(self):
        seen = {}

        def transport(method, url, headers, body, timeout):
            seen.update(method=method, url=url, body=json.loads(body),
                        timeout=timeout)
            return 200, _chat_body("本地模型回复")

        response = self._provider(transport).generate(
            "你好", system_prompt="你是总经理")
        self.assertEqual(response.text, "本地模型回复")
        self.assertEqual(response.provider, "ollama_local")
        self.assertEqual(
            response.usage, {"input_tokens": 11, "output_tokens": 7})
        self.assertEqual(seen["url"], OLLAMA_BASE_URL + "/chat/completions")
        self.assertEqual(seen["body"]["model"], "llama3.1")
        self.assertFalse(seen["body"]["stream"])
        self.assertEqual(seen["body"]["messages"][0]["role"], "system")

    def test_generate_rejects_bad_responses(self):
        for status, body in (
                (500, "secret body text"),
                (200, "not json"),
                (200, json.dumps({"choices": []})),
                (200, json.dumps({"choices": [{"message": {}}]})),
                (200, json.dumps({
                    "choices": [{"message": {"content": "x"}}],
                    "usage": {"prompt_tokens": -1}})),
        ):
            provider = self._provider(lambda *a, s=status, b=body: (s, b))
            with self.assertRaises(ProviderCallError) as ctx:
                provider.generate("hi")
            self.assertNotIn("secret body", str(ctx.exception))

    def test_output_and_input_caps(self):
        provider = self._provider(
            lambda *a: (200, _chat_body("长" * 5000)),
            max_output_chars=100)
        self.assertEqual(len(provider.generate("hi").text), 100)
        with self.assertRaises(ValueError):
            self._provider(lambda *a: (200, "{}"),
                           max_input_chars=5).generate("超过五字输入啊")

    def test_probe_available_and_missing_model(self):
        def transport(method, url, headers, body, timeout):
            self.assertEqual(method, "GET")
            self.assertEqual(url, OLLAMA_BASE_URL + "/models")
            return 200, json.dumps({"data": [
                {"id": "llama3.1:latest"}, {"id": "qwen2.5:7b"}]})

        probe = self._provider(transport).probe()
        self.assertTrue(probe.reachable)
        self.assertTrue(probe.model_available)
        self.assertFalse(probe.degraded_to_mock)
        missing = self._provider(
            transport, model="mistral").probe()
        self.assertTrue(missing.reachable)
        self.assertFalse(missing.model_available)
        self.assertTrue(missing.degraded_to_mock)

    def test_probe_unreachable_degrades(self):
        def transport(*args):
            raise ConnectionError("refused")

        probe = self._provider(transport).probe()
        self.assertFalse(probe.reachable)
        self.assertTrue(probe.degraded_to_mock)
        self.assertIn("Mock", probe.reason)


class LocalPlannerTests(unittest.TestCase):
    def test_mock_plan_validated_and_annotated_only(self):
        planner = build_local_planner(
            transport_enabled=True,
            transport=lambda *a: (200, _chat_body(_plan_text())))
        nodes = planner.decompose(
            goal="巡检项目", tool_id="project.list_directory",
            arguments={"path": "."})
        self.assertEqual(planner.last_source, "ollama_local")
        # DAG/工具/能力平台固定，模型只标注验收与步骤
        self.assertEqual(
            [n.node_id for n in nodes], ["execute", "summarize", "audit"])
        self.assertEqual(nodes[0].tool_id, "project.list_directory")
        self.assertEqual(nodes[0].capability, "project.read")
        self.assertIn("目录清单非空", nodes[0].acceptance)
        self.assertIn("本地模型建议 2 步", nodes[1].title)
        self.assertEqual(nodes[2].agent_id, "safety_supervisor")

    def test_invalid_model_output_falls_back(self):
        planner = build_local_planner(
            transport_enabled=True,
            transport=lambda *a: (200, _chat_body("我拒绝输出 JSON")))
        nodes = planner.decompose(
            goal="巡检项目", tool_id="project.list_directory",
            arguments={})
        self.assertEqual(planner.last_source, "mock_fallback")
        self.assertEqual(nodes[0].tool_id, "project.list_directory")
        self.assertNotIn("目录清单非空", nodes[0].acceptance)

    def test_oversized_plan_rejected_to_mock(self):
        big = json.dumps({
            "goal": "x", "steps": ["步"] * 20,
            "acceptance_criteria": ["好"]}, ensure_ascii=False)
        planner = build_local_planner(
            transport_enabled=True,
            transport=lambda *a: (200, _chat_body(big)))
        planner.decompose(
            goal="巡检项目", tool_id="project.list_directory",
            arguments={})
        self.assertEqual(planner.last_source, "mock_fallback")

    def test_unreachable_ollama_falls_back(self):
        def transport(*args):
            raise ConnectionError("refused")

        planner = build_local_planner(
            transport_enabled=True, transport=transport)
        nodes = planner.decompose(
            goal="巡检项目", tool_id="project.list_directory",
            arguments={})
        self.assertEqual(planner.last_source, "mock_fallback")
        self.assertEqual(len(nodes), 3)

    def test_repair_retry_recovers(self):
        answers = iter(["不是 JSON", _plan_text()])
        planner = build_local_planner(
            transport_enabled=True,
            transport=lambda *a: (200, _chat_body(next(answers))))
        planner.decompose(
            goal="巡检项目", tool_id="project.list_directory",
            arguments={})
        self.assertEqual(planner.last_source, "ollama_local")


class CliTests(unittest.TestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "model.py"), *args],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60, cwd=ROOT)

    def test_cli_ollama_status_and_plan_default_mock(self):
        status = self._run("ollama-status", "--json")
        self.assertEqual(status.returncode, 0, status.stderr)
        payload = json.loads(status.stdout)
        self.assertFalse(payload["transport_enabled"])
        self.assertTrue(payload["probe"]["degraded_to_mock"])
        plan = self._run("ollama-plan", "--goal", "巡检项目", "--json")
        self.assertEqual(plan.returncode, 0, plan.stderr)
        payload = json.loads(plan.stdout)
        self.assertEqual(payload["planner_source"], "mock_fallback")
        self.assertEqual(payload["nodes"][0]["tool"],
                         "project.list_directory")


if __name__ == "__main__":
    unittest.main()
