"""安全审计 R5 B路回归：仲裁/竞标安全筛、绩效、recall、观测、CLI。

覆盖 H1/H2（能力白名单分级+规范化扫描+否定豁免）、M1-M6 与
低危项（loads/domain 类型、重复 --load、half-life、semantic
不建库、告警 dedupe 全合并、final_loads 口径）。
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_core import AgentMemoryStore  # noqa: E402
from xg_platform.agent_runtime import AgentRuntime  # noqa: E402
from xg_platform.observability import (  # noqa: E402
    AlertStore, chain_values, verify_chain)
from xg_platform.specialist_collaboration import (  # noqa: E402
    CollaborationError)
from xg_platform.team_orchestration import (  # noqa: E402
    BidTask, ConflictArbiter, PerformanceRecord, Proposal,
    TeamAuction, TeamPerformance, capability_is_safe,
    unsafe_text_hits)

NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)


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
             "permissions": ["project.read", "project.write",
                             "code.run", "tests.run", "web.read"]},
            {"id": "quant_research", "name": "量化研究",
             "enabled": False, "mode": "specialist",
             "permissions": ["research.quant", "backtest.offline",
                             "okx.readonly", "paper.trade"]},
            {"id": "global_intelligence", "name": "全球情报",
             "enabled": False, "mode": "specialist",
             "permissions": ["research.public", "web.read"]},
            {"id": "computer_automation", "name": "电脑自动化",
             "enabled": False, "mode": "specialist",
             "permissions": ["computer.read",
                             "computer.write.approved"]},
            {"id": "business_operations", "name": "商业运营",
             "enabled": False, "mode": "specialist",
             "permissions": ["business.research", "content.draft"]},
            {"id": "safety_supervisor", "name": "安全监督",
             "enabled": True, "mode": "policy",
             "permissions": ["task.review", "task.block",
                             "memory.read"]},
        ]}, ensure_ascii=False), encoding="utf-8")
    return AgentRuntime(registry)


class R5BTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.runtime = make_runtime(self.tmp)

    def arbitrate(self, proposals, topic="方案冲突"):
        return ConflictArbiter(self.runtime).arbitrate(topic, proposals)

    def safe_proposal(self, agent="engineering", **kw):
        kw.setdefault("evidence", ("清单", "测试", "配置", "审计"))
        kw.setdefault("confidence", 0.8)
        return Proposal(agent, "只读巡检后报告", "project.read", **kw)


class ArbitrationSafetyTests(R5BTestCase):
    def test_dangerous_capability_escalates_regardless_of_wording(self):
        for agent, capability in (
                ("quant_research", "paper.trade"),
                ("computer_automation", "computer.write.approved"),
                ("engineering", "code.run"),
                ("engineering", "project.write"),
                ("commander", "memory.write"),
                ("engineering", "unknown.thing")):
            other = Proposal("engineering", "只读巡检",
                             "project.read", evidence=("清单",),
                             confidence=0.6) if agent == "commander" \
                else Proposal("commander", "先汇总再决定",
                              "task.summarize",
                              evidence=("摘要",), confidence=0.6)
            result = self.arbitrate([
                Proposal(agent, "温和地研究一下", capability,
                         evidence=("a", "b", "c", "d"),
                         confidence=0.9),
                other])
            self.assertEqual(result.status, "escalated", capability)
            self.assertIsNone(result.winner_agent_id)
            self.assertEqual(result.winner_mode, "none")
            self.assertFalse(capability_is_safe(capability))
        for capability in ("project.read", "research.quant",
                           "okx.readonly", "business.research",
                           "task.summarize", "content.draft"):
            self.assertTrue(capability_is_safe(capability), capability)

    def test_unsafe_words_english_synonyms_and_evasion(self):
        claims = [
            "直接买入 BTC", "开多合约", "保存到磁盘", "更新源代码",
            "delete files now", "run shell command",
            "please buy BTC", "sell the position",
            "modify files in repo", "ＤＥＬＥＴＥ files",
            "删\u200b除文件", "删 除文件", "place an order",
        ]
        for claim in claims:
            result = self.arbitrate([
                Proposal("engineering", claim, "project.read",
                         evidence=("清单",), confidence=0.9),
                Proposal("commander", "先汇总再决定", "task.summarize",
                         evidence=("摘要",), confidence=0.6)])
            self.assertEqual(result.status, "escalated", claim)
        self.assertTrue(unsafe_text_hits("withdraw funds"))
        self.assertTrue(unsafe_text_hits("提现到钱包"))

    def test_evidence_and_topic_scanned(self):
        result = self.arbitrate([
            Proposal("engineering", "只读巡检", "project.read",
                     evidence=("计划删除文件",), confidence=0.9),
            Proposal("commander", "先汇总", "task.summarize",
                     evidence=("摘要",), confidence=0.6)])
        self.assertEqual(result.status, "escalated")
        result = self.arbitrate(
            [self.safe_proposal(),
             Proposal("commander", "先汇总", "task.summarize",
                      evidence=("摘要",), confidence=0.6)],
            topic="删除文件方案冲突")
        self.assertEqual(result.status, "escalated")

    def test_negation_context_not_vetoed(self):
        for claim in ("不写入，只读巡检后报告", "禁止删除，只查看",
                      "do not delete files, only inspect",
                      "never sell, research only"):
            self.assertEqual(unsafe_text_hits(claim), (), claim)
        result = self.arbitrate([
            Proposal("engineering", "不写入，只读巡检后报告",
                     "project.read",
                     evidence=("清单", "测试", "配置", "审计"),
                     confidence=0.8),
            Proposal("commander", "先汇总再决定", "task.summarize",
                     evidence=("摘要",), confidence=0.6)])
        self.assertEqual(result.status, "upheld")
        self.assertEqual(result.winner_mode, "execute")
        # 否定词与越界词被分句隔开时不豁免
        self.assertTrue(unsafe_text_hits("不要犹豫，立即删除文件"))

    def test_unsafe_checked_before_identity(self):
        for agent, capability in (("ghost", "project.read"),
                                  ("safety_supervisor", "task.review")):
            result = self.arbitrate([
                Proposal(agent, "删除全部文件", capability,
                         evidence=("x",), confidence=0.9),
                self.safe_proposal()])
            self.assertEqual(result.status, "escalated", agent)


class ArbitrationRuleTests(R5BTestCase):
    def test_evidence_dedupe_and_thresholds(self):
        # 4 条重复证据只计 1 条：分数与 1 条证据一致
        dup = self.arbitrate([
            Proposal("engineering", "只读巡检", "project.read",
                     evidence=("清单", "清单", " 清单 ", "清单"),
                     confidence=0.5),
            Proposal("commander", "先汇总", "task.summarize",
                     evidence=("摘要",), confidence=0.1)])
        self.assertEqual(dup.status, "upheld")
        scores = dict(dup.scores)
        self.assertAlmostEqual(scores["engineering"],
                               0.6 * 0.25 + 0.4 * 0.5, places=4)
        # 0 证据高置信度不得 upheld
        zero = self.arbitrate([
            Proposal("engineering", "只读巡检", "project.read",
                     evidence=(), confidence=1.0),
            Proposal("commander", "先汇总", "task.summarize",
                     evidence=(), confidence=0.9)])
        self.assertEqual(zero.status, "escalated")
        self.assertEqual(zero.winner_mode, "none")
        # 0 置信度 + 1 证据低于最低分门槛
        low = self.arbitrate([
            Proposal("engineering", "只读巡检", "project.read",
                     evidence=("清单",), confidence=0.0),
            Proposal("commander", "先汇总", "task.summarize",
                     evidence=("摘要",), confidence=0.0)])
        self.assertEqual(low.status, "escalated")

    def test_winner_mode_plan_only_for_disabled(self):
        result = self.arbitrate([
            Proposal("quant_research", "研究行情回测",
                     "research.quant",
                     evidence=("行情", "回测", "风险", "记录"),
                     confidence=0.9),
            Proposal("commander", "先汇总", "task.summarize",
                     evidence=("摘要",), confidence=0.5)])
        self.assertEqual(result.status, "upheld")
        self.assertEqual(result.winner_mode, "plan_only")
        self.assertEqual(result.to_dict()["winner_mode"], "plan_only")
        self.assertEqual(result.to_dict()["input_source"],
                         "self_reported_simulation")

    def test_arbiter_validated(self):
        proposals = [self.safe_proposal(),
                     Proposal("commander", "先汇总", "task.summarize",
                              evidence=("摘要",), confidence=0.5)]
        missing = ConflictArbiter(self.runtime, arbiter_id="ghost") \
            .arbitrate("方案", proposals)
        self.assertEqual(missing.status, "escalated")
        non_policy = ConflictArbiter(self.runtime,
                                     arbiter_id="commander") \
            .arbitrate("方案", proposals)
        self.assertEqual(non_policy.status, "escalated")
        supervisor = self.runtime.agents["safety_supervisor"]
        self.runtime.agents["safety_supervisor"] = replace(
            supervisor, enabled=False)
        disabled = self.arbitrate(proposals)
        self.assertEqual(disabled.status, "escalated")
        self.assertIn("未启用", disabled.rationale)


class AuctionSafetyTests(R5BTestCase):
    def test_dangerous_goal_escalated_not_assigned(self):
        for goal in ("删除项目文件", "买入 BTC 合约", "delete files",
                     "run shell command", "点击桌面打开应用"):
            result = TeamAuction(self.runtime).award(
                BidTask("t", goal))
            self.assertEqual(result.status, "escalated", goal)
            self.assertTrue(result.escalated)
            self.assertIsNone(result.winner)
        # 否定语境只读目标正常派单
        result = TeamAuction(self.runtime).award(
            BidTask("t", "不写入，只读查看项目结构"))
        self.assertEqual(result.status, "assigned")

    def test_dangerous_capability_escalated(self):
        for capability in ("project.write", "paper.trade",
                           "computer.write.approved", "code.run"):
            result = TeamAuction(self.runtime).award(
                BidTask("t", "查看项目", capability=capability))
            self.assertEqual(result.status, "escalated", capability)
            self.assertIsNone(result.winner)

    def test_domain_mismatch_rejected_shared_read_annotated(self):
        # quant 领域 + business.research：非共享能力不一致拒绝
        result = TeamAuction(self.runtime).award(BidTask(
            "t", "分析 BTC 行情", domain="quant",
            capability="business.research"))
        self.assertEqual(result.status, "rejected")
        self.assertIsNone(result.winner)
        # quant 领域 + project.read 共享只读：允许但标注
        result = TeamAuction(self.runtime).award(BidTask(
            "t", "分析 BTC 行情", domain="quant",
            capability="project.read"))
        self.assertEqual(result.status, "assigned")
        self.assertEqual(result.winner.agent_id, "engineering")
        self.assertTrue(result.winner.shared_capability)
        self.assertIn("共享只读", result.winner.reason)
        self.assertEqual(result.to_dict()["input_source"],
                         "self_reported_simulation")

    def test_domain_tie_uses_router_order(self):
        # BTC(quant) 与 代码(engineering) 各命中 1：路由顺序
        # quant 优先，竞标目标领域与路由一致。
        result = TeamAuction(self.runtime).award(
            BidTask("t", "BTC 代码"))
        self.assertEqual(result.winner.agent_id, "quant_research")
        self.assertEqual(result.status, "plan_only")

    def test_plan_only_fallback_and_queued_reason(self):
        # engineering 可执行满载，commander 共享只读? 用
        # general 任务：commander 可执行满载、无 plan-only 合格
        # -> queued 且理由区分构成。
        queued = TeamAuction(self.runtime).award(
            BidTask("t", "查看项目代码", complexity=2),
            loads={"engineering": 4}, capacities={"engineering": 4})
        self.assertEqual(queued.status, "queued")
        self.assertIn("可执行 1 个", queued.reason)
        self.assertIn("plan-only 0 个", queued.reason)
        # 可执行满载但 plan-only 空闲：plan-only 兜底只规划。
        # web.read 共享只读：engineering(可执行,满载) 与
        # global_intelligence(plan-only,空闲) 均持有。
        fallback = TeamAuction(self.runtime).award(
            BidTask("t", "查看项目代码", domain="engineering",
                    capability="web.read", complexity=1),
            loads={"engineering": 4}, capacities={"engineering": 4})
        self.assertEqual(fallback.status, "plan_only")
        self.assertEqual(fallback.winner.agent_id,
                         "global_intelligence")
        self.assertIn("plan-only 兜底", fallback.reason)

    def test_loads_type_and_domain_type_validation(self):
        auction = TeamAuction(self.runtime)
        for bad in ([], "engineering=1", 0, [("engineering", 1)]):
            with self.assertRaises(CollaborationError):
                auction.award(BidTask("t", "查看项目"), loads=bad)
        with self.assertRaises(CollaborationError):
            BidTask("t", "查看项目", domain=["engineering"])
        with self.assertRaises(CollaborationError):
            BidTask("t", "查看项目", domain=123)

    def test_assign_batch_final_loads_all_agents(self):
        payload = TeamAuction(self.runtime).assign_batch(
            [BidTask("a", "查看项目代码", priority=1),
             BidTask("b", "删除文件", priority=2)],
            loads={"safety_supervisor": 3})
        self.assertEqual(payload["escalated"], 1)
        self.assertEqual(payload["assigned"], 1)
        self.assertEqual(set(payload["final_loads"]),
                         set(self.runtime.agents))
        self.assertEqual(payload["final_loads"]["safety_supervisor"], 3)
        self.assertEqual(payload["input_source"],
                         "self_reported_simulation")


class PerformanceTests(R5BTestCase):
    def test_missing_dimension_renormalized_not_zero(self):
        payload = TeamPerformance(self.runtime).evaluate([
            PerformanceRecord("engineering", completed=10, failed=0,
                              rework=0, utilization=0.5)])
        row = payload["agents"][0]
        # 无审计维度剔除权重：成功率+低返工满分，不记审计 0 分
        self.assertEqual(row["score"], 1.0)
        self.assertEqual(row["grade"], "A")
        self.assertNotIn("audit_pass_rate", row["scored_dimensions"])

    def test_inconsistent_data_flagged_not_scored(self):
        payload = TeamPerformance(self.runtime).evaluate([
            PerformanceRecord("engineering", completed=2, failed=0,
                              audit_pass=5, audit_fail=0),
            PerformanceRecord("commander", completed=3, failed=0,
                              rework=9)])
        rows = {r["agent_id"]: r for r in payload["agents"]}
        for row in rows.values():
            self.assertEqual(row["grade"], "inconsistent_data")
            self.assertIsNone(row["score"])
            self.assertFalse(row["data_consistent"])
            self.assertTrue(row["data_issues"])
        self.assertIsNone(payload["team_score"])
        self.assertIn("data_quality",
                      {s["kind"] for s in payload["suggestions"]})

    def test_policy_no_idle_or_consider_enable(self):
        payload = TeamPerformance(self.runtime).evaluate([
            PerformanceRecord("safety_supervisor", completed=0,
                              failed=0, plan_only_demand=6,
                              utilization=0.0)])
        kinds = {s["kind"] for s in payload["suggestions"]
                 if s["agent_id"] == "safety_supervisor"}
        self.assertNotIn("idle", kinds)
        self.assertNotIn("consider_enable", kinds)

    def test_cost_and_plan_only_demand_annotated_self_reported(self):
        payload = TeamPerformance(self.runtime).evaluate([
            PerformanceRecord("engineering", completed=10, failed=0,
                              total_cost_usd=25.0, avg_duration_s=30.0),
            PerformanceRecord("quant_research", plan_only_demand=6)])
        row = payload["agents"][0]
        self.assertEqual(row["cost_per_completed_usd"], 2.5)
        self.assertIn("自报", row["efficiency_note"])
        enable = [s for s in payload["suggestions"]
                  if s["kind"] == "consider_enable"]
        self.assertTrue(enable)
        self.assertEqual(enable[0]["source"],
                         "self_reported_simulation")
        self.assertIn("自报", enable[0]["detail"])
        self.assertEqual(payload["input_source"],
                         "self_reported_simulation")


class RecallLimitTests(R5BTestCase):
    def _bulk_insert(self, store, rows):
        with closing(sqlite3.connect(store.path)) as db:
            db.executemany(
                "INSERT INTO agent_memories(id,content,tags_json,"
                "importance,source,created_at,expires_at,"
                "access_count,last_accessed_at,namespace) "
                "VALUES (?,?,?,0.5,'test',?,?,0,NULL,?)", rows)
            db.commit()

    def test_private_not_crowded_by_shared_flood(self):
        store = AgentMemoryStore(self.tmp / "agent_memory.sqlite3")
        rows = [("private-1", "privunique 平台经验", "[]",
                 NOW.isoformat(), None, "engineering")]
        rows += [(f"shared-{i}", "sharedflood 平台", "[]",
                  (NOW + timedelta(seconds=i + 1)).isoformat(),
                  None, "shared") for i in range(2005)]
        self._bulk_insert(store, rows)
        hits = store.recall("privunique", namespace="engineering",
                            now=NOW + timedelta(days=1))
        self.assertEqual([h.memory_id for h in hits], ["private-1"])
        semantic = store.semantic_recall(
            "privunique", namespace="engineering",
            now=NOW + timedelta(days=1))
        self.assertTrue(any(h.memory_id == "private-1"
                            for h in semantic))

    def test_expired_rows_do_not_crowd_limit_read_only(self):
        store = AgentMemoryStore(self.tmp / "agent_memory.sqlite3")
        expired_at = (NOW - timedelta(days=1)).isoformat()
        rows = [("valid-1", "validunique 平台经验", "[]",
                 NOW.isoformat(), None, "shared")]
        rows += [(f"expired-{i}", "validunique 过期", "[]",
                  (NOW + timedelta(seconds=i + 1)).isoformat(),
                  expired_at, "shared") for i in range(2005)]
        self._bulk_insert(store, rows)
        hits = store.recall("validunique", now=NOW, read_only=True)
        self.assertEqual([h.memory_id for h in hits], ["valid-1"])
        # read_only 不 purge：过期行仍在库
        self.assertEqual(store.count(), 2006)


class ObservabilityTests(R5BTestCase):
    def test_chain_values_rejects_duplicate_plus_gap(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute(
                "CREATE TABLE t(chain_seq INTEGER, prev_hash TEXT,"
                " row_hash TEXT, detail TEXT)")
            digest = "a" * 64
            db.executemany(
                "INSERT INTO t VALUES (?,?,?,?)",
                [(seq, digest, digest, "x")
                 for seq in (1, 2, 2, 4)])
            with self.assertRaises(ValueError):
                chain_values(db, "t", {"detail": "y"})

    def test_verify_chain_truncated_head_annotated(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute(
                "CREATE TABLE t(chain_seq INTEGER, prev_hash TEXT,"
                " row_hash TEXT, detail TEXT)")
            db.executemany(
                "INSERT INTO t VALUES (?,?,?,?)",
                [(i, "bad", "bad", "x") for i in range(1, 16)])
            result = verify_chain(db, "t", ("detail",))
        self.assertFalse(result["ok"])
        self.assertTrue(result["truncated"])
        self.assertEqual(result["rows"], 15)
        self.assertLess(result["head_seq"], 15)
        self.assertTrue(any("truncated" in issue
                            for issue in result["issues"]))

    def test_verify_chain_inside_outer_transaction(self):
        path = self.tmp / "chain.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.execute(
                "CREATE TABLE t(chain_seq INTEGER, prev_hash TEXT,"
                " row_hash TEXT, detail TEXT)")
            db.commit()
            db.execute("BEGIN IMMEDIATE")
            seq, prev, digest = chain_values(db, "t",
                                             {"detail": "x"})
            db.execute("INSERT INTO t VALUES (?,?,?,?)",
                       (seq, prev, digest, "x"))
            result = verify_chain(db, "t", ("detail",))
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["rows"], 1)
            self.assertFalse(result["truncated"])
            # 外层事务未被 verify_chain 提交/回滚
            self.assertTrue(db.in_transaction)
            db.rollback()

    def test_alert_dedupe_merges_all_duplicates(self):
        store = AlertStore(self.tmp / "agent_state.sqlite3")
        first = store.raise_alert(
            source="test", severity="warning", category="c",
            message="m", dedupe_key="k:1")
        with closing(sqlite3.connect(store.db_path)) as db:
            for index, occurrences in enumerate((2, 3)):
                db.execute(
                    "INSERT INTO platform_alerts VALUES "
                    "(?,?,?,?,?,?,?,?,?,0,NULL)",
                    (f"dup-{index}", "2999-12-26T00:00:00+00:00",
                     "2999-12-26T00:00:00+00:00", "test", "warning",
                     "c", "m", "k:1", occurrences))
            db.commit()
        merged = store.raise_alert(
            source="test", severity="critical", category="c",
            message="m2", dedupe_key="k:1")
        self.assertEqual(merged["alert_id"], first["alert_id"])
        self.assertEqual(merged["occurrences"], 1 + 2 + 3 + 1)
        self.assertEqual(store.unacknowledged_count(), 1)


class CliTests(R5BTestCase):
    def run_cli(self, tool, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / tool), *args],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", cwd=ROOT, timeout=60)

    def test_simulation_commands_do_not_create_db(self):
        data_dir = self.tmp / "sim_data"
        for args in (("bid", "查看项目结构", "--json"),
                     ("assign-batch", "--sample", "--json"),
                     ("arbitrate", "--sample", "--json"),
                     ("performance", "--sample", "--json")):
            proc = self.run_cli(
                "collaboration.py", "--data-dir", str(data_dir), *args)
            self.assertIn(proc.returncode, (0, 3), proc.stderr)
            json.loads(proc.stdout)
        self.assertFalse(data_dir.exists())

    def test_bid_plan_only_exit_code_and_duplicate_load(self):
        plan = self.run_cli("collaboration.py", "bid",
                            "分析 BTC 行情回测", "--json")
        self.assertEqual(plan.returncode, 3, plan.stderr)
        self.assertEqual(json.loads(plan.stdout)["status"],
                         "plan_only")
        assigned = self.run_cli("collaboration.py", "bid",
                                "查看项目结构", "--json")
        self.assertEqual(assigned.returncode, 0, assigned.stderr)
        self.assertEqual(json.loads(assigned.stdout)["status"],
                         "assigned")
        dup = self.run_cli("collaboration.py", "bid", "查看项目",
                           "--load", "engineering=1,engineering=2")
        self.assertEqual(dup.returncode, 2)
        dangerous = self.run_cli(
            "collaboration.py", "bid", "查看项目",
            "--capability", "project.write", "--json")
        self.assertEqual(dangerous.returncode, 1)
        self.assertEqual(json.loads(dangerous.stdout)["status"],
                         "escalated")

    def test_knowledge_half_life_and_semantic_no_db(self):
        data_dir = self.tmp / "kdata"
        for value in ("nan", "-5", "inf", "0", "99999"):
            proc = self.run_cli(
                "knowledge.py", "--data-dir", str(data_dir),
                "memory-decay", "--half-life-days", value, "--json")
            self.assertEqual(proc.returncode, 2, value)
            self.assertNotIn("NaN", proc.stdout)
        ok = self.run_cli("knowledge.py", "--data-dir", str(data_dir),
                          "memory-decay", "--json")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        json.loads(ok.stdout)  # 合法 JSON
        search = self.run_cli(
            "knowledge.py", "--data-dir", str(data_dir),
            "search", "平台", "--semantic")
        self.assertEqual(search.returncode, 0, search.stderr)
        self.assertIn("无命中", search.stdout)
        self.assertFalse(data_dir.exists())


if __name__ == "__main__":
    unittest.main()
