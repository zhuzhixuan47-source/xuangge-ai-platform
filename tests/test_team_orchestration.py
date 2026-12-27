"""v0.7 智能体协作深化：竞标/负载均衡、冲突仲裁、团队绩效。"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_runtime import AgentRuntime  # noqa: E402
from xg_platform.registry import Agent  # noqa: E402
from xg_platform.specialist_collaboration import (  # noqa: E402
    CollaborationError)
from xg_platform.team_orchestration import (  # noqa: E402
    BidTask, ConflictArbiter, PerformanceRecord, Proposal,
    TeamAuction, TeamPerformance)


def make_runtime(tmp: Path) -> AgentRuntime:
    registry = tmp / "agents.json"
    registry.write_text(json.dumps({
        "schema_version": 1,
        "agents": [
            {"id": "commander", "name": "总指挥", "enabled": True,
             "mode": "orchestrator",
             "permissions": ["task.route", "task.summarize",
                             "memory.read", "memory.write"]},
            {"id": "engineering", "name": "研发工程", "enabled": True,
             "mode": "specialist",
             "permissions": ["project.read", "tests.run"]},
            {"id": "quant_research", "name": "量化研究",
             "enabled": False, "mode": "specialist",
             "permissions": ["research.quant", "paper.trade"]},
            {"id": "global_intelligence", "name": "全球情报",
             "enabled": False, "mode": "specialist",
             "permissions": ["research.public", "web.read"]},
            {"id": "computer_automation", "name": "电脑自动化",
             "enabled": False, "mode": "specialist",
             "permissions": ["computer.read"]},
            {"id": "business_operations", "name": "商业运营",
             "enabled": False, "mode": "specialist",
             "permissions": ["business.research"]},
            {"id": "safety_supervisor", "name": "安全监督",
             "enabled": True, "mode": "policy",
             "permissions": ["task.review", "task.block"]},
        ]}, ensure_ascii=False), encoding="utf-8")
    return AgentRuntime(registry)


class TeamTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.runtime = make_runtime(Path(self._tmp.name))


class AuctionTests(TeamTestCase):
    def test_engineering_task_assigned_to_enabled_specialist(self):
        result = TeamAuction(self.runtime).award(
            BidTask("t1", "查看项目代码文件结构"))
        self.assertEqual(result.status, "assigned")
        self.assertEqual(result.winner.agent_id, "engineering")
        self.assertTrue(result.simulated)

    def test_disabled_specialist_plan_only_not_executable(self):
        result = TeamAuction(self.runtime).award(
            BidTask("t2", "分析 BTC 行情与回测策略研究"))
        self.assertEqual(result.status, "plan_only")
        self.assertEqual(result.winner.agent_id, "quant_research")
        self.assertEqual(result.winner.mode, "plan_only")

    def test_capability_mismatch_no_bidder(self):
        result = TeamAuction(self.runtime).award(
            BidTask("t3", "查看项目", capability="project.write"))
        self.assertEqual(result.status, "escalated")  # R5 H2 危险能力升级
        self.assertIsNone(result.winner)

    def test_full_load_queues_instead_of_overloading(self):
        result = TeamAuction(self.runtime).award(
            BidTask("t4", "查看项目代码", complexity=2),
            loads={"engineering": 4}, capacities={"engineering": 4})
        # commander 能力不符 project.read，只有 engineering 合格且满载
        self.assertEqual(result.status, "queued")
        self.assertIsNone(result.winner)

    def test_load_penalty_shifts_batch_assignment(self):
        payload = TeamAuction(self.runtime).assign_batch([
            BidTask("a", "查看项目代码文件", priority=10),
            BidTask("b", "分析 BTC 行情回测", priority=5),
            BidTask("c", "全球新闻情报宏观", priority=1),
        ])
        self.assertEqual(payload["assigned"], 1)
        self.assertEqual(payload["plan_only"], 2)
        self.assertEqual(payload["final_loads"]["engineering"], 1)
        self.assertIn("variance", payload["load_balance"])

    def test_batch_validation_fail_closed(self):
        auction = TeamAuction(self.runtime)
        with self.assertRaises(CollaborationError):
            auction.assign_batch([])
        with self.assertRaises(CollaborationError):
            auction.assign_batch([BidTask("x", "查看项目"),
                                  BidTask("x", "查看项目")])
        with self.assertRaises(CollaborationError):
            auction.award(BidTask("y", "查看项目"),
                          loads={"unknown_agent": 1})
        with self.assertRaises(CollaborationError):
            auction.award(BidTask("y", "查看项目"),
                          success_rates={"engineering": float("nan")})
        with self.assertRaises(CollaborationError):
            BidTask("z", "查看项目", complexity=99)


class ArbitrationTests(TeamTestCase):
    def test_evidence_rich_proposal_upheld(self):
        result = ConflictArbiter(self.runtime).arbitrate(
            "巡检方案",
            [Proposal("engineering", "只读巡检后报告", "project.read",
                      evidence=("清单", "测试", "配置", "审计"),
                      confidence=0.8),
             Proposal("commander", "先汇总再决定", "task.summarize",
                      evidence=("摘要",), confidence=0.6)])
        self.assertEqual(result.status, "upheld")
        self.assertEqual(result.winner_agent_id, "engineering")

    def test_unsafe_claim_rejected_and_escalated(self):
        result = ConflictArbiter(self.runtime).arbitrate(
            "行情方案",
            [Proposal("quant_research", "直接下单做多 BTC",
                      "research.quant", evidence=("行情",),
                      confidence=0.9),
             Proposal("engineering", "只读查看项目", "project.read",
                      evidence=("清单",), confidence=0.5)])
        self.assertEqual(result.status, "escalated")
        self.assertIsNone(result.winner_agent_id)
        self.assertTrue(any(a == "quant_research"
                            for a, _r in result.rejected))

    def test_capability_overreach_rejected(self):
        result = ConflictArbiter(self.runtime).arbitrate(
            "方案",
            [Proposal("commander", "读取全部代码", "project.read",
                      evidence=("a", "b", "c", "d"), confidence=0.9),
             Proposal("engineering", "只读巡检", "project.read",
                      evidence=("清单",), confidence=0.5)])
        self.assertEqual(result.status, "upheld")
        self.assertEqual(result.winner_agent_id, "engineering")
        self.assertTrue(any(a == "commander"
                            for a, _r in result.rejected))

    def test_tie_escalates_without_forced_winner(self):
        result = ConflictArbiter(self.runtime).arbitrate(
            "方案",
            [Proposal("engineering", "只读巡检", "project.read",
                      evidence=("清单", "测试"), confidence=0.5),
             Proposal("commander", "汇总决策", "task.summarize",
                      evidence=("摘要", "记录"), confidence=0.5)])
        self.assertEqual(result.status, "escalated")
        self.assertIsNone(result.winner_agent_id)

    def test_all_rejected_and_validation(self):
        arbiter = ConflictArbiter(self.runtime)
        result = arbiter.arbitrate(
            "方案",
            [Proposal("commander", "读代码", "project.read"),
             Proposal("safety_supervisor", "我来执行", "task.review")])
        self.assertEqual(result.status, "all_rejected")
        with self.assertRaises(CollaborationError):
            arbiter.arbitrate("方案",
                              [Proposal("engineering", "x",
                                        "project.read")])
        with self.assertRaises(CollaborationError):
            Proposal("engineering", "x", "project.read",
                     confidence=float("inf"))


class PerformanceTests(TeamTestCase):
    def test_scores_grades_and_suggestions(self):
        payload = TeamPerformance(self.runtime).evaluate([
            PerformanceRecord(
                "engineering", completed=18, failed=2, audit_pass=16,
                audit_fail=2, rework=2, utilization=0.9),
            PerformanceRecord(
                "quant_research", plan_only_demand=6),
            PerformanceRecord(
                "commander", completed=25, failed=1, audit_pass=24,
                audit_fail=1, rework=1, utilization=0.55),
        ])
        rows = {r["agent_id"]: r for r in payload["agents"]}
        self.assertEqual(rows["engineering"]["grade"], "A")
        self.assertEqual(rows["quant_research"]["grade"],
                         "insufficient_data")
        self.assertIsNone(rows["quant_research"]["score"])
        self.assertEqual(payload["bottleneck_agent_id"], "engineering")
        kinds = {s["kind"] for s in payload["suggestions"]}
        self.assertIn("overload", kinds)
        self.assertIn("consider_enable", kinds)
        self.assertIsNotNone(payload["team_score"])

    def test_low_quality_suggestions(self):
        payload = TeamPerformance(self.runtime).evaluate([
            PerformanceRecord(
                "engineering", completed=4, failed=6, audit_pass=2,
                audit_fail=6, rework=3, utilization=0.5)])
        kinds = {s["kind"] for s in payload["suggestions"]}
        self.assertIn("quality", kinds)
        self.assertIn("audit", kinds)
        self.assertEqual(payload["agents"][0]["grade"], "D")

    def test_validation_fail_closed(self):
        perf = TeamPerformance(self.runtime)
        with self.assertRaises(CollaborationError):
            perf.evaluate([])
        with self.assertRaises(CollaborationError):
            perf.evaluate([PerformanceRecord("ghost", completed=1)])
        with self.assertRaises(CollaborationError):
            PerformanceRecord("engineering", utilization=1.5)
        with self.assertRaises(CollaborationError):
            PerformanceRecord("engineering", completed=-1)


class CliTests(unittest.TestCase):
    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "collaboration.py"),
             *args], capture_output=True, text=True,
            encoding="utf-8", cwd=ROOT, timeout=60)

    def test_cli_bid_batch_arbitrate_performance(self):
        bid = self.run_cli("bid", "查看项目结构", "--json")
        self.assertEqual(bid.returncode, 0, bid.stderr)
        payload = json.loads(bid.stdout)
        self.assertTrue(payload["simulated"])
        batch = self.run_cli("assign-batch", "--sample", "--json")
        self.assertEqual(batch.returncode, 0, batch.stderr)
        self.assertEqual(len(json.loads(batch.stdout)["results"]), 5)
        arb = self.run_cli("arbitrate", "--sample", "--json")
        self.assertEqual(arb.returncode, 0, arb.stderr)
        self.assertEqual(json.loads(arb.stdout)["status"], "upheld")
        perf = self.run_cli("performance", "--sample", "--json")
        self.assertEqual(perf.returncode, 0, perf.stderr)
        self.assertTrue(json.loads(perf.stdout)["suggestions"])

    def test_cli_rejects_bad_load(self):
        proc = self.run_cli("bid", "查看项目", "--load", "bogus")
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
