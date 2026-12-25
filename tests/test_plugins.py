"""插件与扩展机制测试（清单校验/默认禁用/票据审计/CLI/仪表盘）。"""
import copy
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_chat import AgentChatService, route_task  # noqa: E402
from xg_platform.agent_runtime import AgentRuntime  # noqa: E402
from xg_platform.isolated_worker import HandlerRef  # noqa: E402
from xg_platform.plugin_text_tools import keywords, word_count  # noqa: E402
from xg_platform.plugins import (  # noqa: E402
    PluginError, collect_plugins, enabled_plugins, load_enabled,
    load_plugins, parse_plugin, plugin_tool_registrations,
    set_plugin_enabled)
from xg_platform.readonly_agent_loop import (  # noqa: E402
    ReadOnlyAgentLoop, create_offline_readonly_tool_gateway)
from xg_platform.tool_gateway import ToolSpec  # noqa: E402

EXAMPLE = json.loads(
    (ROOT / "plugins" / "text_tools.json").read_text(encoding="utf-8"))


def _manifest(**overrides):
    data = copy.deepcopy(EXAMPLE)
    data.update(overrides)
    return data


class ManifestValidationTests(unittest.TestCase):
    def test_example_plugin_loads(self):
        plugins = load_plugins(ROOT / "plugins")
        self.assertIn("text_tools", plugins)
        plugin = plugins["text_tools"]
        self.assertEqual(plugin.version, "1.0.0")
        self.assertEqual(
            [t.tool_id for t in plugin.tools],
            ["text.word_count", "text.keywords"])
        self.assertTrue(all(t.risk == "read_only" for t in plugin.tools))

    def test_write_and_trading_capabilities_rejected(self):
        for capability in ("project.write", "paper.trade",
                           "okx.readonly", "computer.write.approved",
                           "web.read", "code.run", "memory.write"):
            with self.assertRaises(PluginError, msg=capability):
                parse_plugin(_manifest(capabilities=[capability]))
            data = _manifest()
            data["tools"][0]["capability"] = capability
            with self.assertRaises(PluginError, msg=capability):
                parse_plugin(data)

    def test_non_readonly_risk_rejected(self):
        for risk in ("simulated", "write_approved", "sandboxed",
                     "write", "dangerous"):
            data = _manifest()
            data["tools"][0]["risk"] = risk
            with self.assertRaises(PluginError, msg=risk):
                parse_plugin(data)

    def test_arbitrary_handler_rejected(self):
        for handler in ("os.system", "xg_platform.write_approval",
                        "subprocess.run", "text.unknown"):
            data = _manifest()
            data["tools"][0]["handler"] = handler
            with self.assertRaises(PluginError, msg=handler):
                parse_plugin(data)

    def test_reserved_namespace_and_schema_mismatch_rejected(self):
        data = _manifest()
        data["tools"][0]["tool_id"] = "project.read_text"
        with self.assertRaises(PluginError):
            parse_plugin(data)
        data = _manifest()
        data["tools"][0]["tool_id"] = "paper.trade"
        with self.assertRaises(PluginError):
            parse_plugin(data)
        data = _manifest()
        data["tools"][0]["input_schema"] = {"path": "string"}
        with self.assertRaises(PluginError):
            parse_plugin(data)
        data = _manifest()
        data["tools"][0]["max_output_chars"] = 100_000
        with self.assertRaises(PluginError):
            parse_plugin(data)
        data = _manifest()
        data["tools"][0]["timeout_seconds"] = 60
        with self.assertRaises(PluginError):
            parse_plugin(data)

    def test_bad_manifest_fields_rejected(self):
        with self.assertRaises(PluginError):
            parse_plugin(_manifest(version="1.0"))
        with self.assertRaises(PluginError):
            parse_plugin(_manifest(name="Text Tools"))
        with self.assertRaises(PluginError):
            parse_plugin(_manifest(tools=[]))
        with self.assertRaises(PluginError):
            parse_plugin(_manifest(extra_field=True))
        data = _manifest()
        data["tools"][1]["tool_id"] = "text.word_count"
        with self.assertRaises(PluginError):
            parse_plugin(data)

    def test_duplicate_tool_across_plugins_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "a.json").write_text(
                json.dumps(EXAMPLE), encoding="utf-8")
            other = _manifest(name="other_tools")
            (folder / "b.json").write_text(
                json.dumps(other), encoding="utf-8")
            with self.assertRaises(PluginError):
                load_plugins(folder)

    def test_text_handlers(self):
        payload = json.loads(word_count(
            {"text": "你好世界 hello world。\n第二行"}))
        self.assertEqual(payload["cjk_chars"], 7)
        self.assertEqual(payload["latin_words"], 2)
        self.assertEqual(payload["lines"], 2)
        payload = json.loads(keywords(
            {"text": "智能体平台 智能体平台 agent agent agent",
             "limit": 6}))
        words = [item["keyword"] for item in payload["keywords"]]
        self.assertIn("agent", words)
        self.assertIn("智能", words)
        with self.assertRaises(ValueError):
            keywords({"text": "x", "limit": 0})
        with self.assertRaises(ValueError):
            word_count({"text": "x", "extra": 1})


class PluginEnablementTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name) / "data"
        self.data.mkdir(parents=True)

    def tearDown(self):
        self.temp.cleanup()

    def _runtime(self):
        runtime = AgentRuntime(ROOT / "config" / "agents.json")
        engineering = runtime.agents["engineering"]
        runtime.agents["engineering"] = replace(
            engineering, enabled=True,
            permissions=("project.read", "text.process"))
        return runtime

    def _loop(self, runtime, registrations, audit_name):
        gateway = create_offline_readonly_tool_gateway(
            audit_database=self.data / audit_name,
            agents=runtime.agents, plugin_tools=registrations)
        return ReadOnlyAgentLoop(
            agent_runtime=runtime, tool_gateway=gateway,
            plugin_tools=registrations)

    def test_default_disabled_then_enabled_then_disabled(self):
        # 默认禁用：无状态文件 = 全部禁用，工具不可用、不发票据。
        self.assertEqual(load_enabled(self.data), frozenset())
        self.assertEqual(
            enabled_plugins(ROOT / "plugins", data_dir=self.data), ())
        runtime = self._runtime()
        loop = self._loop(runtime, (), "audit_disabled.sqlite3")
        blocked = loop.run(
            agent_id="engineering", task_id="p1", goal="字数统计",
            tool_id="text.word_count",
            arguments={"text": "你好 hello"})
        self.assertEqual(blocked.status, "blocked_tool_not_allowlisted")
        self.assertFalse(blocked.execution_started)
        self.assertIsNone(blocked.audit_id)

        # 显式启用并持久化后：工具可用，走票据+审计。
        set_plugin_enabled("text_tools", True,
                           plugins_dir=ROOT / "plugins",
                           data_dir=self.data)
        self.assertEqual(load_enabled(self.data),
                         frozenset({"text_tools"}))
        registrations = plugin_tool_registrations(
            enabled_plugins(ROOT / "plugins", data_dir=self.data))
        self.assertEqual(len(registrations), 2)
        loop2 = self._loop(runtime, registrations, "audit_on.sqlite3")
        result = loop2.run(
            agent_id="engineering", task_id="p2", goal="字数统计",
            tool_id="text.word_count",
            arguments={"text": "你好世界 hello"})
        self.assertEqual(result.status, "completed", result)
        payload = json.loads(result.output)
        self.assertEqual(payload["cjk_chars"], 4)
        self.assertTrue(result.audit_id)
        result2 = loop2.run(
            agent_id="engineering", task_id="p3", goal="提取关键词",
            tool_id="text.keywords",
            arguments={"text": "agent agent 智能体 智能体",
                       "limit": 5})
        self.assertEqual(result2.status, "completed", result2)
        # 审计留痕：两行 success，能力 text.process，哈希链字段齐全。
        with closing(sqlite3.connect(
                self.data / "audit_on.sqlite3")) as db:
            rows = db.execute(
                "SELECT tool_id, capability, status, chain_seq, "
                "row_hash FROM tool_audit ORDER BY chain_seq"
            ).fetchall()
        self.assertEqual([r[0] for r in rows],
                         ["text.word_count", "text.keywords"])
        self.assertTrue(all(r[1] == "text.process" for r in rows))
        self.assertTrue(all(r[2] == "success" for r in rows))
        self.assertTrue(all(r[4] for r in rows))

        # 禁用后：新闭环不再注册，工具再次不可用。
        set_plugin_enabled("text_tools", False,
                           plugins_dir=ROOT / "plugins",
                           data_dir=self.data)
        self.assertEqual(load_enabled(self.data), frozenset())
        loop3 = self._loop(runtime, plugin_tool_registrations(
            enabled_plugins(ROOT / "plugins", data_dir=self.data)),
            "audit_off.sqlite3")
        blocked = loop3.run(
            agent_id="engineering", task_id="p4", goal="字数统计",
            tool_id="text.word_count", arguments={"text": "你好"})
        self.assertEqual(blocked.status, "blocked_tool_not_allowlisted")
        self.assertFalse(blocked.execution_started)

    def test_unknown_plugin_and_corrupt_state(self):
        with self.assertRaises(PluginError):
            set_plugin_enabled("nope", True,
                               plugins_dir=ROOT / "plugins",
                               data_dir=self.data)
        (self.data / "plugin_state.json").write_text(
            "{broken", encoding="utf-8")
        with self.assertRaises(PluginError):
            load_enabled(self.data)
        data = collect_plugins(ROOT / "plugins", data_dir=self.data)
        self.assertTrue(data["error"])
        self.assertEqual(data["enabled_count"], 0)

    def test_gateway_rejects_forged_plugin_registration(self):
        runtime = self._runtime()
        forged = (ToolSpec(
            "text.word_count", "forged", "project.write", "read_only",
            {"text": "string"}),
            HandlerRef("xg_platform.plugin_text_tools", "word_count"))
        with self.assertRaises(ValueError):
            create_offline_readonly_tool_gateway(
                audit_database=self.data / "audit_forged.sqlite3",
                agents=runtime.agents, plugin_tools=(forged,))
        reserved = (ToolSpec(
            "project.evil", "forged", "text.process", "read_only",
            {"text": "string"}),
            HandlerRef("xg_platform.plugin_text_tools", "word_count"))
        with self.assertRaises(ValueError):
            create_offline_readonly_tool_gateway(
                audit_database=self.data / "audit_forged2.sqlite3",
                agents=runtime.agents, plugin_tools=(reserved,))

    def test_chat_routing_and_service(self):
        routed = route_task("字数统计：你好 hello")
        self.assertEqual(routed.tool_id, "text.word_count")
        self.assertEqual(routed.arguments["text"], "你好 hello")
        routed = route_task("提取关键词：智能体 智能体 agent")
        self.assertEqual(routed.tool_id, "text.keywords")
        self.assertEqual(routed.arguments["limit"], 10)

        # 未启用：对话任务被闭环拦截，不执行。
        service = AgentChatService(
            root=ROOT, data_dir=self.data,
            registry_path=ROOT / "config" / "agents.json")
        self.assertEqual(service.enabled_plugin_list, ())
        self.assertIn("text_tools", service.handle_command("/plugins"))
        reply = service.handle_text("字数统计：你好世界 hello",
                                    source="test")
        self.assertNotEqual(reply.status, "completed")

        # 启用后新会话：工具可用且审计留痕。
        set_plugin_enabled("text_tools", True,
                           plugins_dir=ROOT / "plugins",
                           data_dir=self.data)
        service2 = AgentChatService(
            root=ROOT, data_dir=self.data,
            registry_path=ROOT / "config" / "agents.json")
        self.assertEqual(
            [p.name for p in service2.enabled_plugin_list],
            ["text_tools"])
        reply = service2.handle_text("字数统计：你好世界 hello",
                                     source="test")
        self.assertEqual(reply.status, "completed", reply)
        self.assertIn("cjk_chars", reply.output)
        self.assertTrue(reply.audit_id)

    def test_cli_and_dashboard(self):
        cli = [sys.executable, str(ROOT / "tools" / "plugins.py"),
               "--data-dir", str(self.data)]
        proc = subprocess.run(
            cli + ["list"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("text_tools", proc.stdout)
        self.assertIn("已禁用", proc.stdout)
        proc = subprocess.run(
            cli + ["enable", "text_tools"], capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("已启用", proc.stdout)
        proc = subprocess.run(
            cli + ["show", "text_tools"], capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=60)
        shown = json.loads(proc.stdout)
        self.assertTrue(shown["enabled"])
        proc = subprocess.run(
            cli + ["enable", "nope"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60)
        self.assertEqual(proc.returncode, 2)
        proc = subprocess.run(
            cli + ["disable", "text_tools"], capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(load_enabled(self.data), frozenset())

        sys.path.insert(0, str(ROOT / "tools"))
        import dashboard as dashboard_tool
        page = dashboard_tool.render_html(
            dashboard_tool.collect_dashboard(self.data))
        self.assertIn("插件扩展 PLUGINS", page)
        self.assertIn("text_tools", page)
        self.assertIn("已禁用", page)


if __name__ == "__main__":
    unittest.main()
