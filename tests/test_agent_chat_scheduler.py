"""智能体对话入口 + 定时巡检测试（全离线、只读、零成本）。"""
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from xg_platform.agent_chat import build_chat_service, route_task
from xg_platform.agent_scheduler import AgentScheduler, next_daily_run

ROOT = Path(__file__).resolve().parents[1]


def write_registry(path: Path):
    path.write_text(json.dumps({"schema_version": 1, "agents": [
        {"id": "commander", "name": "总指挥", "enabled": True,
         "mode": "orchestrator",
         "permissions": ["task.route", "task.summarize",
                         "memory.read", "memory.write"]},
        {"id": "engineering", "name": "研发工程", "enabled": False,
         "mode": "specialist",
         "permissions": ["project.read", "project.write", "tests.run"]},
        {"id": "quant_research", "name": "量化研究", "enabled": False,
         "mode": "specialist", "permissions": ["okx.readonly"]},
        {"id": "safety_supervisor", "name": "安全监督", "enabled": True,
         "mode": "policy",
         "permissions": ["task.review", "task.block", "memory.read"]},
    ]}), encoding="utf-8")


class RouterTests(unittest.TestCase):
    def test_engineering_routes(self):
        cases = {
            "读取 README.md": ("project.read_text",
                               {"path": "README.md"}),
            "查看项目结构": ("project.list_directory", {"path": ""}),
            "做一次项目巡检": ("project.list_directory", {"path": ""}),
            "查看 git 状态": ("project.git_status", {"path": ""}),
            "系统信息": ("project.system_info", {}),
            "查看 src 目录": ("project.list_directory",
                              {"path": "src"}),
        }
        for text, (tool, args) in cases.items():
            routed = route_task(text)
            self.assertEqual(routed.action, "execute", text)
            self.assertEqual(routed.tool_id, tool, text)
            self.assertEqual(routed.arguments, args, text)

    def test_search_and_grep_routes(self):
        grep = route_task("搜索包含 Guardian 的文件")
        self.assertEqual(grep.tool_id, "project.grep_files")
        self.assertEqual(grep.arguments["query"], "Guardian")
        search = route_task("查找文件 *.py")
        self.assertEqual(search.tool_id, "project.search_files")

    def test_write_quant_and_greeting_not_executed(self):
        write = route_task("帮我修改文件 README.md")
        self.assertEqual(write.action, "blocked_write")
        self.assertIsNone(write.tool_id)
        quant = route_task("看看 BTC 行情能不能做多")
        self.assertEqual(quant.action, "planned_only")
        self.assertEqual(quant.routed_agent, "quant_research")
        self.assertIsNone(quant.tool_id)
        greet = route_task("你好")
        self.assertEqual(greet.action, "greet")

    def test_audit_focus_routes_to_auditor(self):
        routed = route_task("审计一下项目结构")
        self.assertEqual(routed.routed_agent, "safety_supervisor")
        self.assertEqual(routed.action, "execute")


class ChatServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        td = Path(self.temp.name)
        self.registry = td / "agents.json"
        write_registry(self.registry)
        self.data = td / "data"
        self.service = build_chat_service(
            root=ROOT, data_dir=self.data, registry_path=self.registry)

    def test_natural_language_end_to_end_and_history(self):
        reply = self.service.handle_text("查看项目结构")
        self.assertEqual(reply.status, "completed")
        self.assertEqual(reply.verdict, "PASS")
        self.assertEqual(reply.tool_id, "project.list_directory")
        self.assertIn("entries", reply.output)
        self.assertTrue(reply.audit_id)
        tasks = self.service.tasks.recent(5)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["status"], "completed")
        self.assertEqual(self.service.memory.count(), 2)  # 经验+复盘
        # 配置文件未被改动：engineering 持久配置仍禁用。
        config = json.loads(self.registry.read_text(encoding="utf-8"))
        engineering = [a for a in config["agents"]
                       if a["id"] == "engineering"][0]
        self.assertFalse(engineering["enabled"])
        # 会话级覆盖只给只读权限。
        session = self.service.runtime.agents["engineering"]
        self.assertTrue(session.enabled)
        self.assertEqual(session.permissions, ("project.read",))

    def test_write_and_quant_recorded_not_executed(self):
        write = self.service.handle_text("删除 README.md")
        self.assertEqual(write.status, "blocked_write")
        quant = self.service.handle_text("BTC 行情分析")
        self.assertEqual(quant.status, "planned_not_executable")
        self.assertEqual(self.service.memory.count(), 0)
        statuses = [t["status"] for t in self.service.tasks.recent(5)]
        self.assertEqual(sorted(statuses),
                         ["blocked_write", "planned_not_executable"])

    def test_commands(self):
        self.service.handle_text("查看项目结构")
        status = self.service.handle_command("/status")
        self.assertIn("总指挥", status)
        self.assertIn("本会话只读执行已启用", status)
        self.assertIn("待审批写请求 0 条", status)
        memory = self.service.handle_command("/memory")
        self.assertIn("长期记忆共 2 条", memory)
        recall = self.service.handle_command("/memory 项目巡检")
        self.assertIn("记忆召回", recall)
        approvals = self.service.handle_command("/approvals")
        self.assertIn("待审批写请求 0 条", approvals)
        tasks = self.service.handle_command("/tasks")
        self.assertIn("completed", tasks)
        schedule = self.service.handle_command("/schedule")
        self.assertIn("暂无定时任务", schedule)
        self.assertIn("/status", self.service.handle_command("/help"))
        self.assertEqual(self.service.handle_command("/exit"), "__EXIT__")
        self.assertIsNone(self.service.handle_command("查看项目结构"))

    def test_approvals_command_readonly_pending(self):
        db_path = self.data / "approvals.sqlite3"
        with closing(sqlite3.connect(db_path)) as db:
            db.execute(
                "CREATE TABLE write_requests (request_id TEXT, "
                "agent_id TEXT, path TEXT, summary TEXT, status TEXT, "
                "created_at TEXT, expires_at TEXT)")
            db.execute(
                "INSERT INTO write_requests VALUES ('r1','engineering',"
                "'docs/x.md','改文档','pending','2026-12-25T00:00:00',"
                "'2026-12-25T01:00:00')")
            db.commit()
        text = self.service.handle_command("/approvals")
        self.assertIn("待审批写请求 1 条", text)
        self.assertIn("docs/x.md", text)
        self.assertIn("待审批写请求 1 条",
                      self.service.handle_command("/status"))

    def test_no_session_executor_plans_only(self):
        service = build_chat_service(
            root=ROOT, data_dir=Path(self.temp.name) / "data2",
            registry_path=self.registry, enable_session_executor=False)
        reply = service.handle_text("查看项目结构")
        self.assertEqual(reply.status, "planned_not_executable")
        self.assertEqual(service.memory.count(), 0)


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.scheduler = AgentScheduler(
            Path(self.temp.name) / "agent_state.sqlite3")
        self.now = datetime(2026, 12, 25, 8, 0, tzinfo=timezone.utc)

    def test_add_interval_and_daily_next_run(self):
        interval = self.scheduler.add_job(
            name="每小时巡检", goal="查看项目结构",
            tool_id="project.list_directory", arguments={"path": ""},
            interval_seconds=3600, now=self.now)
        self.assertEqual(interval.next_run_at,
                         (self.now + timedelta(hours=1)).isoformat())
        daily = self.scheduler.add_job(
            name="每日巡检", goal="查看项目结构",
            tool_id="project.list_directory", arguments={"path": ""},
            daily_time="09:00", now=self.now)
        self.assertEqual(daily.next_run_at,
                         "2026-12-25T09:00:00+00:00")
        self.assertEqual(
            next_daily_run("09:00", after=self.now.replace(hour=10)),
            datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc))

    def test_validation_rejects_write_tools_and_bad_schedule(self):
        for kwargs in (
                dict(tool_id="project.write_text", interval_seconds=3600),
                dict(tool_id="okx.query", interval_seconds=3600),
                dict(tool_id="paper.trade", interval_seconds=3600),
                dict(tool_id="project.list_directory",
                     interval_seconds=30),
                dict(tool_id="project.list_directory",
                     daily_time="25:00"),
                dict(tool_id="project.list_directory"),
                dict(tool_id="project.list_directory",
                     interval_seconds=3600, daily_time="09:00")):
            with self.assertRaises(ValueError, msg=str(kwargs)):
                self.scheduler.add_job(
                    name="x", goal="y", arguments={"path": ""},
                    now=self.now, **kwargs)

    def test_tick_due_success_advances_and_no_rerun(self):
        self.scheduler.add_job(
            name="立即巡检", goal="查看项目结构",
            tool_id="project.list_directory", arguments={"path": ""},
            interval_seconds=3600, run_immediately=True, now=self.now)
        calls = []

        def runner(job):
            calls.append(job.job_id)
            return {"status": "completed", "summary": "ok",
                    "audit_id": "a1", "verdict": "PASS"}

        outcomes = self.scheduler.tick(runner, now=self.now)
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0].status, "completed")
        self.assertFalse(outcomes[0].alert_created)
        self.assertEqual(
            self.scheduler.tick(runner, now=self.now), [])
        self.assertEqual(len(calls), 1)
        runs = self.scheduler.recent_runs()
        self.assertEqual(runs[0].status, "completed")
        job = self.scheduler.list_jobs()[0]
        self.assertEqual(job.last_status, "completed")
        self.assertEqual(job.next_run_at,
                         (self.now + timedelta(hours=1)).isoformat())

    def test_tick_failure_alert_and_disabled_skipped(self):
        self.scheduler.add_job(
            name="会失败", goal="巡检", tool_id="project.system_info",
            interval_seconds=3600, run_immediately=True, now=self.now)
        self.scheduler.add_job(
            name="停用", goal="巡检", tool_id="project.system_info",
            interval_seconds=3600, run_immediately=True, enabled=False,
            now=self.now)

        def runner(job):
            raise RuntimeError("boom")

        outcomes = self.scheduler.tick(runner, now=self.now)
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0].status, "failed")
        self.assertTrue(outcomes[0].alert_created)
        alerts = self.scheduler.alerts(unacknowledged_only=True)
        self.assertEqual(len(alerts), 1)
        self.assertIn("会失败", alerts[0]["message"])
        self.assertEqual(self.scheduler.recent_runs()[0].status,
                         "failed")


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name) / "data"

    def run_cli(self, script, *args, stdin=None):
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / script),
             "--data-dir", str(self.data), *args],
            input=stdin, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)

    def test_agent_chat_one_shot_json_and_repl(self):
        proc = self.run_cli("agent_chat.py", "--json", "查看项目结构")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["verdict"], "PASS")
        repl = self.run_cli(
            "agent_chat.py", stdin="/status\n/tasks\n/exit\n")
        self.assertEqual(repl.returncode, 0, repl.stderr)
        self.assertIn("本地对话入口状态", repl.stdout)
        self.assertIn("completed", repl.stdout)

    def test_scheduler_cli_add_tick_alerts(self):
        init = self.run_cli("agent_scheduler.py", "init-default")
        self.assertEqual(init.returncode, 0, init.stderr)
        self.assertIn("每日项目巡检", init.stdout)
        add = self.run_cli(
            "agent_scheduler.py", "add", "--name", "立即巡检",
            "--goal", "查看项目结构", "--interval", "3600",
            "--run-now", "--arguments", '{"path": ""}')
        self.assertEqual(add.returncode, 0, add.stderr)
        tick = self.run_cli("agent_scheduler.py", "tick", "--once")
        self.assertEqual(tick.returncode, 0, tick.stderr)
        self.assertIn("completed", tick.stdout)
        listing = self.run_cli("agent_scheduler.py", "list")
        self.assertIn("立即巡检", listing.stdout)
        alerts = self.run_cli("agent_scheduler.py", "alerts")
        self.assertIn("无未确认告警", alerts.stdout)
        # 写工具任务定义被拒绝。
        bad = self.run_cli(
            "agent_scheduler.py", "add", "--name", "写", "--goal", "写",
            "--tool", "project.write_text", "--interval", "3600")
        self.assertEqual(bad.returncode, 1)
        self.assertIn("拒绝", bad.stdout)


if __name__ == "__main__":
    unittest.main()
