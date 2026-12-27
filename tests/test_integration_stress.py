"""平台集成测试与压力测试（离线、零成本、隔离临时数据）。

覆盖：端到端用户旅程（对话→技能→目标→报告→备份→健康）、
多任务/审计链/记忆/知识/告警并发无竞态无丢失、故障注入
（数据库损坏恢复、磁盘满模拟、进程中断后状态一致性）、
性能基准模块与 CLI。规模刻意压小，Windows 全量不超时。
"""
from __future__ import annotations

import errno
import importlib.util
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_chat import build_chat_service  # noqa: E402
from xg_platform.agent_core import (  # noqa: E402
    AgentMemoryStore, CoordinationAudit)
from xg_platform.agent_goals import (  # noqa: E402
    GoalRunner, GoalStore, StepResult)
from xg_platform.agent_improvement import collect_evaluation  # noqa: E402
from xg_platform.benchmark import (  # noqa: E402
    collect_benchmark, run_benchmarks, save_benchmark)
from xg_platform.data_backup import (  # noqa: E402
    create_backup, list_backups, restore_drill, verify_backup)
from xg_platform.knowledge_base import KnowledgeBase  # noqa: E402
from xg_platform.observability import (  # noqa: E402
    AlertStore, collect_health, verify_audit_chains)


def _make_root(base: Path) -> Path:
    """临时平台根：真实 config/skills 拷贝，data 隔离。"""
    root = base / "platform"
    (root / "config").mkdir(parents=True)
    (root / "skills").mkdir()
    (root / "data").mkdir()
    # R8 H2: 工具读根绑定服务根，临时根须自洽（含 src/ 结构，
    # 不再靠读真实根 listing 命中目标验收标记）。
    (root / "src" / "xg_platform").mkdir(parents=True)
    for name in ("agents.json", "write_policy.json",
                 "web_fetch.json", "code_sandbox.json"):
        shutil.copyfile(ROOT / "config" / name, root / "config" / name)
    for skill in (ROOT / "skills").glob("*.json"):
        shutil.copyfile(skill, root / "skills" / skill.name)
    (root / "README.md").write_text("# 集成测试\n", encoding="utf-8")
    return root


def _load_dashboard():
    spec = importlib.util.spec_from_file_location(
        "dashboard_bench", ROOT / "tools" / "dashboard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class EndToEndJourneyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = _make_root(Path(self.tmp.name))
        self.data = self.root / "data"
        self.service = build_chat_service(
            root=self.root, data_dir=self.data,
            registry_path=self.root / "config" / "agents.json")

    def test_full_user_journey(self):
        # 1) 对话：自然语言只读任务
        reply = self.service.handle_text("查看项目结构")
        self.assertEqual(reply.status, "completed", reply.summary)
        self.assertEqual(reply.verdict, "PASS")
        self.assertTrue(reply.audit_id)

        # 2) 技能：项目巡检三步
        skill_reply = self.service.handle_text("做一次项目巡检")
        self.assertEqual(skill_reply.status, "completed",
                         skill_reply.summary)
        self.assertEqual(skill_reply.tool_id,
                         "skill:project_inspection")

        # 3) 目标：自主循环两步 + 审计验收
        store = GoalStore(self.data / "agent_state.sqlite3")
        goal = store.create(
            title="集成巡检目标",
            description="查看项目结构；查看系统信息",
            acceptance=["src", "cpu_count"],
            max_steps=5, max_cost_usd="0.10")

        def executor(task, _goal, _index):
            step = self.service.handle_text(
                task, source=f"goal:{goal.goal_id}")
            return StepResult(
                status="completed" if step.status == "completed"
                else step.status,
                output=step.output, summary=step.summary,
                audit_id=step.audit_id)

        result = GoalRunner(
            store, executor, memory=self.service.memory,
            improvement=self.service.improvement).run(goal.goal_id)
        self.assertEqual(result.status, "completed", result.summary)
        self.assertEqual(result.verdict, "PASS")

        # 4) 报告：经写审批门落盘
        report = self.service.handle_text("生成报告")
        self.assertEqual(report.status, "completed", report.summary)
        report_file = self.data / "reports" / "platform_report.md"
        self.assertTrue(report_file.is_file())
        self.assertIn("能力评估",
                      report_file.read_text(encoding="utf-8"))

        # 5) 备份：创建 + 校验 + 恢复演练
        backup = create_backup(self.root, keep=3)
        self.assertTrue(verify_backup(Path(backup["path"]))["ok"])
        drill = restore_drill(Path(backup["path"]),
                              Path(self.tmp.name) / "drill")
        self.assertTrue(drill["ok"], drill["issues"])

        # 6) 健康：全绿 + 三条审计链完整 + 评估可聚合
        # （磁盘余量属宿主环境，mock 隔离，避免 CI 小磁盘误报）
        usage = shutil.disk_usage(self.data)
        fake_usage = type(usage)(
            usage.total, usage.used, 50 * 1024 ** 3)
        with mock.patch("xg_platform.observability.shutil.disk_usage",
                        return_value=fake_usage):
            health = collect_health(self.root, self.data)
        self.assertGreaterEqual(health["score"], 90, health["issues"])
        for chain in verify_audit_chains(self.data):
            self.assertTrue(chain["ok"], chain)
            if chain["table"] in ("console_audit",
                                  "federation_audit"):
                continue  # 控制台手动运行/联邦离线骨架，旅程中未启动
            self.assertGreater(chain["rows"], 0, chain)
        evaluation = collect_evaluation(self.data)
        self.assertGreater(evaluation["tasks"]["total"], 0)
        self.assertGreater(evaluation["reviews"]["total"], 0)


class ConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.data = self.base / "data"
        self.data.mkdir()

    def test_audit_chain_concurrent_writes_no_fork_no_loss(self):
        path = self.data / "coordination_audit.sqlite3"
        CoordinationAudit(path)  # 预初始化建表

        def worker(worker_id):
            audit = CoordinationAudit(path)
            for index in range(25):
                audit.record(
                    "stress", from_role="general_manager",
                    to_role="auditor",
                    envelope_id=f"w{worker_id}-{index}",
                    detail="concurrent audit write")

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(worker, range(8)))
        events = CoordinationAudit(path).events()
        self.assertEqual(len(events), 200)
        self.assertEqual([e["chain_seq"] for e in events],
                         list(range(1, 201)))
        chains = {c["table"]: c
                  for c in verify_audit_chains(self.data)}
        self.assertTrue(chains["coordination_audit"]["ok"],
                        chains["coordination_audit"])

    def test_memory_concurrent_remember_and_recall(self):
        path = self.data / "agent_memory.sqlite3"
        AgentMemoryStore(path)

        def worker(worker_id):
            store = AgentMemoryStore(path)
            for index in range(20):
                store.remember(
                    f"并发记忆 w{worker_id} 第{index}条 Guardian 审计",
                    tags=["stress"], importance=0.6)
                hits = store.recall("Guardian 审计", limit=5)
                assert hits, "recall must hit under concurrency"

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(worker, range(8)))
        store = AgentMemoryStore(path)
        self.assertEqual(store.count(), 160)
        with closing(sqlite3.connect(path)) as db:
            accessed = db.execute(
                "SELECT COALESCE(SUM(access_count),0) "
                "FROM agent_memories").fetchone()[0]
        self.assertGreater(accessed, 0)

    def test_knowledge_concurrent_same_and_distinct_docs(self):
        path = self.data / "knowledge.sqlite3"
        KnowledgeBase(path)

        def same_doc(_):
            return KnowledgeBase(path).add(
                title="同一文档", source="stress:same",
                content="并发入库同一内容 Guardian",
                source_type="document")

        def distinct_doc(worker_id):
            kb = KnowledgeBase(path)
            return [kb.add(
                title=f"文档 {worker_id}-{i}",
                source=f"stress:{worker_id}-{i}",
                content=f"并发知识 {worker_id} {i} 审计链",
                source_type="document") for i in range(10)]

        with ThreadPoolExecutor(max_workers=8) as pool:
            same_ids = list(pool.map(same_doc, range(8)))
            list(pool.map(distinct_doc, range(8)))
        self.assertEqual(len(set(same_ids)), 1)
        self.assertEqual(KnowledgeBase(path).count(), 1 + 80)

    def test_alert_dedupe_concurrent_occurrences_exact(self):
        path = self.data / "agent_state.sqlite3"
        AlertStore(path)

        def worker(_):
            store = AlertStore(path)
            for _index in range(25):
                store.raise_alert(
                    source="stress", severity="warning",
                    category="concurrent", message="并发告警",
                    dedupe_key="stress:one")

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(worker, range(8)))
        alerts = AlertStore(path).list_alerts()
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["occurrences"], 200)

    def test_chat_tasks_concurrent_separate_services(self):
        root = _make_root(self.base)
        data = root / "data"
        build_chat_service(  # 预初始化全部表
            root=root, data_dir=data,
            registry_path=root / "config" / "agents.json")

        def worker(worker_id):
            service = build_chat_service(
                root=root, data_dir=data,
                registry_path=root / "config" / "agents.json",
                session_id=f"stress-{worker_id}")
            return service.handle_text("查看项目结构")

        with ThreadPoolExecutor(max_workers=6) as pool:
            replies = list(pool.map(worker, range(6)))
        for reply in replies:
            self.assertEqual(reply.status, "completed", reply.summary)
            self.assertEqual(reply.verdict, "PASS")
        self.assertEqual(len({r.audit_id for r in replies}), 6)
        for chain in verify_audit_chains(data):
            self.assertTrue(chain["ok"], chain)
        with closing(sqlite3.connect(
                data / "agent_state.sqlite3")) as db:
            tasks = db.execute(
                "SELECT COUNT(*) FROM agent_tasks "
                "WHERE status='completed'").fetchone()[0]
        self.assertGreaterEqual(tasks, 6)


class FaultInjectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = _make_root(self.base)
        self.data = self.root / "data"

    def test_corrupt_database_detected_and_backup_recovers(self):
        memory = AgentMemoryStore(self.data / "agent_memory.sqlite3")
        memory.remember("损坏前的重要经验 Guardian", importance=0.9)
        backup = create_backup(self.root, keep=3)

        # 故障注入：覆写库文件头模拟损坏
        db_path = self.data / "agent_memory.sqlite3"
        raw = bytearray(db_path.read_bytes())
        raw[:64] = b"NOT-A-SQLITE-DATABASE!" + b"\x00" * 42
        db_path.write_bytes(bytes(raw))

        health = collect_health(self.root, self.data)
        self.assertLess(health["score"], 100)
        failed = [c for c in health["checks"]
                  if c["status"] == "fail"]
        self.assertTrue(
            any("agent_memory" in c["name"] for c in failed),
            health["checks"])
        # 评估聚合不因损坏崩溃
        collect_evaluation(self.data)

        # 备份恢复演练：数据完好、链完整
        drill = restore_drill(Path(backup["path"]),
                              self.base / "drill")
        self.assertTrue(drill["ok"], drill["issues"])
        restored = AgentMemoryStore(
            Path(drill["drill_dir"]) / "data"
            / "agent_memory.sqlite3")
        self.assertEqual(restored.count(), 1)
        self.assertTrue(restored.recall("Guardian"))

    def test_disk_full_backup_leaves_no_partial_zip(self):
        AgentMemoryStore(self.data / "agent_memory.sqlite3") \
            .remember("磁盘满模拟", importance=0.5)
        enospc = OSError(errno.ENOSPC, "No space left on device")
        with mock.patch(
                "xg_platform.data_backup.shutil.copyfile",
                side_effect=enospc):
            with self.assertRaises(OSError):
                create_backup(self.root, keep=3)
        backup_dir = self.data / "backups"
        self.assertEqual(list_backups(backup_dir), [])
        leftovers = [p.name for p in backup_dir.iterdir()
                     if p.name.startswith(".xg-backup-")] \
            if backup_dir.is_dir() else []
        self.assertEqual(leftovers, [])

    def test_disk_full_dashboard_keeps_original(self):
        dashboard = _load_dashboard()
        output = self.data / "dashboard.html"
        output.write_text("ORIGINAL", encoding="utf-8")
        enospc = OSError(errno.ENOSPC, "No space left on device")
        with mock.patch.object(dashboard.os, "replace",
                               side_effect=enospc):
            with self.assertRaises(OSError):
                dashboard.generate(self.data, output)
        self.assertEqual(output.read_text(encoding="utf-8"),
                         "ORIGINAL")

    def test_process_killed_mid_goal_recovers_consistently(self):
        db_path = self.data / "agent_state.sqlite3"
        child_code = (
            "import sys, time\n"
            f"sys.path.insert(0, {str(ROOT / 'src')!r})\n"
            "from xg_platform.agent_goals import GoalStore\n"
            f"store = GoalStore({str(db_path)!r})\n"
            "goal = store.create(title='中断目标', "
            "description='查看项目结构', acceptance=['src'])\n"
            "store.update(goal.goal_id, status='running', "
            "steps_used=1)\n"
            "print(goal.goal_id, flush=True)\n"
            "time.sleep(60)\n")
        proc = subprocess.Popen(
            [sys.executable, "-c", child_code],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace")
        try:
            goal_id = proc.stdout.readline().strip()
            self.assertTrue(goal_id.startswith("goal-"), goal_id)
        finally:
            proc.kill()
            proc.wait(timeout=30)
            proc.stdout.close()
            proc.stderr.close()

        store = GoalStore(db_path)
        self.assertEqual(store.get(goal_id).status, "running")
        # 新鲜 running 不回收（可能仍有活跃 runner）
        self.assertEqual(store.recover_interrupted(
            stale_after_seconds=3600), [])
        # 时间流逝后回收：failed + 审计 + 不自动重放
        stale = (datetime.now(timezone.utc)
                 - timedelta(hours=2)).isoformat()
        with closing(sqlite3.connect(db_path)) as db:
            db.execute("UPDATE agent_goals SET updated_at=? "
                       "WHERE goal_id=?", (stale, goal_id))
            db.commit()
        recovered = store.recover_interrupted(
            stale_after_seconds=3600)
        self.assertEqual([r["goal_id"] for r in recovered], [goal_id])
        goal = store.get(goal_id)
        self.assertEqual(goal.status, "failed")
        self.assertIn("未自动重放", goal.summary)
        events = [e["event"] for e in store.audit_events(goal_id)]
        self.assertIn("goal_interrupted_recovered", events)
        # 回收后可人工重跑并完成
        result = GoalRunner(
            store,
            lambda task, _g, _i: StepResult(
                status="completed", output="src 目录",
                summary="ok", audit_id="audit-1")).run(goal_id)
        self.assertEqual(result.status, "completed")


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / "data"
        self.data.mkdir()

    def test_run_benchmarks_isolated_and_complete(self):
        result = run_benchmarks(
            root=ROOT, memory_items=30, knowledge_items=20,
            recall_iterations=10, search_iterations=10,
            task_iterations=1)
        self.assertEqual(result["total_errors"], 0, result)
        names = {r["name"] for r in result["results"]}
        self.assertEqual(names, {
            "memory_recall", "knowledge_search", "audit_chain_write",
            "audit_chain_verify", "health_collect", "task_execute"})
        for row in result["results"]:
            self.assertGreater(row["iterations"], 0)
            self.assertGreaterEqual(row["p95_ms"], row["p50_ms"])
            self.assertGreater(row["ops_per_sec"], 0)
        # 保存 + 读取 + 仪表盘区渲染
        save_benchmark(self.data, result)
        loaded = collect_benchmark(self.data)
        self.assertTrue(loaded["available"])
        dashboard = _load_dashboard()
        page = dashboard.render_html(
            dashboard.collect_dashboard(self.data))
        self.assertIn("性能基准 BENCHMARK", page)
        self.assertIn("长期记忆召回", page)

    def test_benchmark_cli_quick_json_and_save(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "benchmark.py"),
             "--quick", "--save", "--data-dir", str(self.data),
             "--json"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=180)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["total_errors"], 0)
        self.assertTrue((self.data / "benchmark.json").is_file())

    def test_collect_benchmark_degrades_on_corrupt(self):
        (self.data / "benchmark.json").write_text(
            "{broken", encoding="utf-8")
        loaded = collect_benchmark(self.data)
        self.assertFalse(loaded["available"])
        self.assertEqual(loaded["results"], [])


if __name__ == "__main__":
    unittest.main()
