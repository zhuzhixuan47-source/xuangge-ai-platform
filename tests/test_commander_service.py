import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from xg_platform.commander_service import CommanderService
from xg_platform.cost_guard import CostLedger, CostPolicy, PriceSnapshot
from xg_platform.memory_store import ProjectMemory
from xg_platform.model_provider import MockProvider, ProviderConfig, ProviderManager
from xg_platform.offline_model_gateway import (
    GatewayTestFixture, GatewayUsage, OfflineModelGateway,
)
from xg_platform.task_store import TaskStore


class CommanderServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(__file__).parents[1]
        self.store = TaskStore(Path(self.temp.name) / "tasks.json")
        self.memory = ProjectMemory(Path(self.temp.name) / "memory.sqlite3")
        self.manager = ProviderManager(ProviderConfig(max_requests=3))
        self.commander = CommanderService(
            self.root / "config" / "agents.json", self.store, self.manager,
            memory=self.memory,
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_allowed_task_flows_through_router_agent_and_mock_model(self):
        result = self.commander.submit("检查平台结构", domain="general")
        self.assertEqual(result["status"], "approved_not_executed")
        self.assertEqual(result["plan"]["agent_id"], "commander")
        self.assertEqual(result["task"]["state"], "approved")
        self.assertEqual(result["agent_result"]["status"], "planned_only")
        self.assertFalse(result["agent_result"]["execution_started"])
        self.assertEqual(result["collaboration_result"]["status"], "planned_only")
        self.assertEqual(len(result["collaboration_result"]["subtasks"]), 1)
        self.assertEqual(result["collaboration_result"]["subtasks"][0]["agent_id"], "commander")
        self.assertEqual(result["model_assistance"]["provider"], "mock")
        self.assertFalse(result["model_assistance"]["execution_authorized"])
        self.assertFalse(result["execution_started"])
        self.assertEqual(result["memory_context"], [])
        self.assertEqual(result["model_budget"]["used"], 1)

    def test_relevant_memory_is_retrieved_with_source_and_passed_to_agent(self):
        saved = self.memory.add(
            "architecture", "检查平台结构时先确认模块边界",
            source="docs/ARCHITECTURE.md", tags=["architecture"],
        )
        result = self.commander.submit("检查平台结构")
        self.assertEqual(len(result["memory_context"]), 1)
        self.assertEqual(result["memory_context"][0]["id"], saved["id"])
        self.assertEqual(result["memory_context"][0]["source"], "docs/ARCHITECTURE.md")
        self.assertIn("参考了 1 条项目记忆", result["agent_result"]["summary"])
        self.assertFalse(result["execution_started"])

    def test_rule_decomposer_routes_multi_domain_goal_but_disabled_agents_stay_blocked(self):
        result = self.commander.submit("检查代码并研究市场")
        subtasks = result["collaboration_result"]["subtasks"]
        self.assertEqual(
            [item["agent_id"] for item in subtasks],
            ["engineering", "global_intelligence"],
        )
        self.assertTrue(all(item["status"] == "blocked_agent_disabled" for item in subtasks))
        self.assertEqual(result["collaboration_result"]["status"], "blocked")
        self.assertFalse(result["collaboration_result"]["execution_started"])
        self.assertFalse(result["execution_started"])

    def test_domain_default_is_used_when_goal_has_no_keyword_match(self):
        subtasks = self.commander.decomposer.decompose("帮我分析一下", domain="quant")
        self.assertEqual(len(subtasks), 1)
        self.assertEqual(subtasks[0].agent_id, "quant_research")
        self.assertEqual(subtasks[0].capability, "research.quant")

    def test_high_risk_task_does_not_read_memory_or_call_agent_or_model(self):
        result = self.commander.submit("真实转账", action="transfer_funds")
        self.assertEqual(result["status"], "awaiting_explicit_approval")
        self.assertIsNone(result["agent_result"])
        self.assertIsNone(result["model_assistance"])
        self.assertEqual(result["memory_context"], [])
        self.assertEqual(result["model_budget"]["used"], 0)

    def test_explicitly_approved_high_risk_task_still_does_not_start_ai_planning(self):
        result = self.commander.submit(
            "真实交易", action="real_trade", explicit_approval=True
        )
        self.assertEqual(result["status"], "approved_not_executed")
        self.assertIsNone(result["collaboration_result"])
        self.assertIsNone(result["agent_result"])
        self.assertIsNone(result["model_assistance"])
        self.assertEqual(result["model_budget"]["used"], 0)
        self.assertFalse(result["execution_started"])

    def test_disabled_specialist_is_blocked_without_model_call(self):
        result = self.commander.submit("研究市场", domain="intelligence")
        self.assertEqual(result["status"], "blocked_agent_disabled")
        self.assertIsNone(result["agent_result"])
        self.assertIsNone(result["model_assistance"])
        self.assertEqual(result["memory_context"], [])
        self.assertEqual(result["model_budget"]["used"], 0)

    def test_unknown_action_fails_closed_without_model_call(self):
        result = self.commander.submit("未知动作", action="run_anything")
        self.assertEqual(result["status"], "blocked")
        self.assertIsNone(result["agent_result"])
        self.assertIsNone(result["model_assistance"])
        self.assertEqual(result["memory_context"], [])
        self.assertEqual(result["model_budget"]["used"], 0)

    def test_model_budget_limit_does_not_start_execution(self):
        manager = ProviderManager(ProviderConfig(max_requests=1))
        service = CommanderService(
            self.root / "config" / "agents.json",
            TaskStore(Path(self.temp.name) / "other.json"), manager,
            memory=self.memory,
        )
        first = service.submit("第一个规划")
        second = service.submit("第二个规划")
        self.assertFalse(first["execution_started"])
        self.assertFalse(second["execution_started"])
        self.assertEqual(second["agent_result"]["status"], "planned_only")
        self.assertIsNone(second["model_assistance"])
        self.assertIn("budget exhausted", second["model_error"])
        self.assertEqual(second["task"]["state"], "approved")


    def _make_offline_gateway(self, *, per_request="0.05"):
        price = PriceSnapshot(
            model="mock-v1",
            input_usd_per_million=Decimal("1"),
            output_usd_per_million=Decimal("2"),
            version="commander-test-v1",
            source_url="https://example.com/commander-test-pricing",
            verified_at=datetime.now(timezone.utc).isoformat(),
        )
        ledger = CostLedger(
            Path(self.temp.name) / "commander-costs.sqlite3",
            CostPolicy(Decimal(per_request), Decimal("0.1"), Decimal("1")),
        )
        provider = MockProvider(ProviderConfig())
        provider.calls = 0
        original = provider.generate

        def counted(prompt, *, system_prompt=""):
            provider.calls += 1
            return original(prompt, system_prompt=system_prompt)

        provider.generate = counted
        gateway = OfflineModelGateway(provider, ledger, price)
        return gateway, provider, ledger

    def test_offline_gateway_is_used_only_with_explicit_test_fixture(self):
        gateway, provider, ledger = self._make_offline_gateway()
        service = CommanderService(
            self.root / "config" / "agents.json",
            TaskStore(Path(self.temp.name) / "gateway-tasks.json"),
            memory=self.memory,
            offline_gateway=gateway,
        )
        result = service.submit(
            "检查平台结构",
            offline_model_fixture=GatewayTestFixture(
                10_000, 1_000, GatewayUsage(500, 100)
            ),
        )
        self.assertEqual(provider.calls, 1)
        self.assertEqual(result["model_assistance"]["provider"], "mock")
        self.assertFalse(result["model_assistance"]["execution_authorized"])
        self.assertEqual(result["model_assistance"]["simulated_charge_usd"], "0.0007")
        self.assertEqual(result["model_budget"]["used"], 1)
        self.assertFalse(result["execution_started"])
        self.assertEqual(ledger.summary()["pending"], 0)

    def test_offline_gateway_without_fixture_fails_closed(self):
        gateway, provider, ledger = self._make_offline_gateway()
        service = CommanderService(
            self.root / "config" / "agents.json",
            TaskStore(Path(self.temp.name) / "no-fixture-tasks.json"),
            memory=self.memory,
            offline_gateway=gateway,
        )
        result = service.submit("检查平台结构")
        self.assertIsNone(result["model_assistance"])
        self.assertIn("explicit test token fixture", result["model_error"])
        self.assertEqual(provider.calls, 0)
        self.assertEqual(ledger.summary()["entries"], 0)
        self.assertFalse(result["execution_started"])

    def test_offline_gateway_budget_rejection_does_not_call_provider_or_execute(self):
        gateway, provider, ledger = self._make_offline_gateway(per_request="0.000001")
        service = CommanderService(
            self.root / "config" / "agents.json",
            TaskStore(Path(self.temp.name) / "budget-tasks.json"),
            memory=self.memory,
            offline_gateway=gateway,
        )
        result = service.submit(
            "检查平台结构",
            offline_model_fixture=GatewayTestFixture(
                10_000, 1_000, GatewayUsage(500, 100)
            ),
        )
        self.assertIsNone(result["model_assistance"])
        self.assertIn("per-request", result["model_error"])
        self.assertEqual(provider.calls, 0)
        self.assertEqual(ledger.summary()["entries"], 0)
        self.assertFalse(result["execution_started"])
        self.assertFalse(result["agent_result"]["execution_started"])

    def test_high_risk_task_never_calls_offline_gateway(self):
        gateway, provider, ledger = self._make_offline_gateway()
        service = CommanderService(
            self.root / "config" / "agents.json",
            TaskStore(Path(self.temp.name) / "high-risk-gateway-tasks.json"),
            memory=self.memory,
            offline_gateway=gateway,
        )
        result = service.submit(
            "真实转账",
            action="transfer_funds",
            offline_model_fixture=GatewayTestFixture(
                10_000, 1_000, GatewayUsage(500, 100)
            ),
        )
        self.assertIsNone(result["model_assistance"])
        self.assertEqual(provider.calls, 0)
        self.assertEqual(ledger.summary()["entries"], 0)
        self.assertEqual(result["model_budget"]["used"], 0)
        self.assertFalse(result["execution_started"])

if __name__ == "__main__":
    unittest.main()
