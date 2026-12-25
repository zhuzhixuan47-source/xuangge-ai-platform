import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from xg_platform.agent_runtime import AgentRuntime
from xg_platform.cost_guard import CostLedger, CostPolicy, PriceSnapshot
from xg_platform.model_provider import MockProvider, ProviderConfig
from xg_platform.offline_model_gateway import (
    GatewayPolicy, GatewayTestFixture, GatewayUsage, OfflineModelGateway,
)
from xg_platform.openai_compatible_provider import (
    OpenAICompatibleConfig, OpenAICompatibleProvider, ProviderCallError,
    ProviderNotEnabledError,
)
from xg_platform.readonly_agent_loop import (
    ReadOnlyAgentLoop, create_offline_readonly_tool_gateway,
)


def write_registry(path: Path, *, engineering_enabled=True):
    path.write_text(json.dumps({"schema_version": 1, "agents": [
        {"id": "commander", "name": "总指挥", "enabled": True,
         "mode": "orchestrator", "permissions": ["task.route"]},
        {"id": "engineering", "name": "研发工程",
         "enabled": engineering_enabled, "mode": "specialist",
         "permissions": ["project.read"]},
        {"id": "safety_supervisor", "name": "安全监督", "enabled": True,
         "mode": "policy", "permissions": ["task.review"]},
    ]}), encoding="utf-8")


class ReadOnlyAgentLoopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        td = Path(self.temp.name)
        self.registry = td / "agents.json"
        write_registry(self.registry)
        self.runtime = AgentRuntime(self.registry)
        self.audit = td / "audit.sqlite3"
        self.tool_gateway = create_offline_readonly_tool_gateway(
            audit_database=self.audit, agents=self.runtime.agents)
        price = PriceSnapshot(
            model="mock-v1", input_usd_per_million=Decimal("1"),
            output_usd_per_million=Decimal("2"), version="offline-test-v1",
            source_url="https://example.com/offline-pricing",
            verified_at=datetime.now(timezone.utc).isoformat())
        self.ledger = CostLedger(
            td / "ledger.sqlite3",
            CostPolicy(Decimal("0.01"), Decimal("0.1"), Decimal("1")))
        self.model_gateway = OfflineModelGateway(
            MockProvider(ProviderConfig()), self.ledger, price,
            GatewayPolicy(max_requests=2))
        self.loop = ReadOnlyAgentLoop(
            agent_runtime=self.runtime, tool_gateway=self.tool_gateway,
            model_gateway=self.model_gateway)
        self.fixture = GatewayTestFixture(1000, 1000, GatewayUsage(100, 200))

    def run_loop(self, **overrides):
        args = dict(agent_id="engineering", task_id="t1", goal="读 README",
                    tool_id="project.read_text",
                    arguments={"path": "README.md"},
                    model_fixture=self.fixture)
        args.update(overrides)
        return self.loop.run(**args)

    def audit_rows(self):
        with closing(sqlite3.connect(self.audit)) as db:
            return db.execute(
                "SELECT agent_id, tool_id, status FROM tool_audit").fetchall()

    def test_end_to_end_readonly_loop_completes_with_audit_and_charge(self):
        result = self.run_loop()
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.tool_status, "success")
        self.assertTrue(result.execution_started)
        self.assertIn("content", json.loads(result.output))
        self.assertEqual(result.simulated_charge_usd, "0.0005")
        self.assertIn("[MOCK:", result.model_text)
        rows = self.audit_rows()
        self.assertEqual(rows, [("engineering", "project.read_text", "success")])

    def test_write_tool_rejected_before_ticket_or_model(self):
        result = self.run_loop(tool_id="project.write_text",
                               arguments={"path": "x.md"})
        # Write tool exists but is default-disabled pending human
        # approval; still refused before any ticket or model call.
        self.assertEqual(result.status, "blocked_write_not_enabled")
        self.assertFalse(result.execution_started)
        self.assertEqual(self.audit_rows(), [])
        self.assertEqual(self.model_gateway.requests_started, 0)

    def test_agent_without_capability_blocked(self):
        result = self.run_loop(agent_id="commander")
        self.assertEqual(result.status, "blocked_capability")
        self.assertEqual(self.audit_rows(), [])

    def test_disabled_agent_blocked(self):
        write_registry(self.registry, engineering_enabled=False)
        runtime = AgentRuntime(self.registry)
        loop = ReadOnlyAgentLoop(
            agent_runtime=runtime,
            tool_gateway=create_offline_readonly_tool_gateway(
                audit_database=Path(self.temp.name) / "audit2.sqlite3",
                agents=runtime.agents),
            model_gateway=self.model_gateway)
        result = loop.run(
            agent_id="engineering", task_id="t", goal="读",
            tool_id="project.read_text", arguments={"path": "README.md"},
            model_fixture=self.fixture)
        self.assertEqual(result.status, "blocked_agent_disabled")

    def test_model_quota_exhaustion_fails_closed_before_tool(self):
        self.assertEqual(self.run_loop(task_id="a").status, "completed")
        self.assertEqual(self.run_loop(task_id="b").status, "completed")
        third = self.run_loop(task_id="c")
        self.assertEqual(third.status, "blocked_model_gateway")
        self.assertFalse(third.execution_started)
        self.assertEqual(len(self.audit_rows()), 2)

    def test_forbidden_path_fails_closed_with_audit(self):
        result = self.run_loop(arguments={"path": "../secrets.txt"})
        self.assertEqual(result.status, "failed")
        self.assertEqual(self.audit_rows()[0][2], "failed")


class OpenAICompatibleProviderTests(unittest.TestCase):
    def test_defaults_point_at_meta_muse_spark(self):
        config = OpenAICompatibleConfig()
        self.assertEqual(config.base_url, "https://api.meta.ai/v1")
        self.assertEqual(config.model, "muse-spark-1.3")
        self.assertEqual(config.api_key_env, "MODEL_API_KEY")
        self.assertFalse(config.transport_enabled)

    def test_non_allowlisted_base_url_rejected(self):
        for url in ("https://evil.example/v1", "http://api.meta.ai/v1",
                    "https://api.meta.ai.evil.example/v1"):
            with self.assertRaises(ValueError):
                OpenAICompatibleConfig(base_url=url)

    def test_disabled_transport_prepares_but_never_sends(self):
        calls = []
        provider = OpenAICompatibleProvider(
            transport=lambda *a: calls.append(a) or (200, "{}"),
            environ={"MODEL_API_KEY": "sk-test-not-real"})
        plan = provider.prepare("hello", system_prompt="sys")
        self.assertEqual(plan.url, "https://api.meta.ai/v1/responses")
        self.assertNotIn("sk-test", plan.body_json)
        with self.assertRaises(ProviderNotEnabledError):
            provider.generate("hello")
        self.assertEqual(calls, [])

    def test_missing_key_fails_closed(self):
        provider = OpenAICompatibleProvider(
            config=OpenAICompatibleConfig(transport_enabled=True),
            transport=lambda *a: (200, "{}"), environ={})
        with self.assertRaises(ProviderNotEnabledError):
            provider.generate("hello")

    def test_mock_http_roundtrip_and_key_not_leaked(self):
        seen = {}

        def transport(method, url, headers, body, timeout):
            seen.update(method=method, url=url, headers=dict(headers),
                        body=json.loads(body))
            return 200, json.dumps({
                "model": "muse-spark-1.3", "output_text": "规划完成",
                "usage": {"input_tokens": 11, "output_tokens": 7}})

        provider = OpenAICompatibleProvider(
            config=OpenAICompatibleConfig(transport_enabled=True),
            transport=transport, environ={"MODEL_API_KEY": "sk-test-not-real"})
        response = provider.generate("目标", system_prompt="只规划")
        self.assertEqual(response.text, "规划完成")
        self.assertEqual(response.usage,
                         {"input_tokens": 11, "output_tokens": 7})
        self.assertEqual(seen["headers"]["Authorization"],
                         "Bearer sk-test-not-real")
        self.assertEqual(seen["body"]["model"], "muse-spark-1.3")
        self.assertFalse(seen["body"]["store"])
        self.assertNotIn("sk-test", repr(provider.config))
        self.assertNotIn("sk-test", repr(response))

    def test_provider_http_error_sanitized(self):
        provider = OpenAICompatibleProvider(
            config=OpenAICompatibleConfig(transport_enabled=True),
            transport=lambda *a: (500, "sk-test-not-real leaked body"),
            environ={"MODEL_API_KEY": "sk-test-not-real"})
        with self.assertRaises(ProviderCallError) as ctx:
            provider.generate("hello")
        self.assertNotIn("sk-test", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
