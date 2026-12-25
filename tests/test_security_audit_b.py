"""安全审计修复组 B 回归测试（调度/规则/技能/对话，全离线）。

覆盖：调度 tick 前定义复验与单 tick 上限、规则规范化执行/
_detect 兜底/入队路由筛查/task_failed 自循环/fullmatch/limit
类型、技能与插件参数与文件上限/深层 JSON、对话状态类型降级/
re.sub 替换注入/session fullmatch/last_goal 防递归、路径正则
线性与非 str 输入。
"""
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform import agent_chat, conversation  # noqa: E402
from xg_platform.agent_chat import build_chat_service, route_task  # noqa: E402
from xg_platform.agent_scheduler import AgentScheduler  # noqa: E402
from xg_platform.automation_rules import (  # noqa: E402
    RuleEngine, RuleError, validate_action, validate_condition)
from xg_platform.conversation import (  # noqa: E402
    ConversationContext, ConversationStore, resolve_references)
from xg_platform.plugins import (  # noqa: E402
    PluginError, load_enabled, load_plugins)
from xg_platform.skills import (  # noqa: E402
    SkillError, load_skills, parse_skill, render_arguments)
from xg_platform.task_queue import TaskQueue  # noqa: E402

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)


def _skill_data(**overrides):
    data = {
        "name": "demo_skill", "title": "演示技能",
        "description": "只读演示",
        "triggers": ["演示技能"],
        "capabilities": ["project.read"],
        "parameters": {"path": "src"},
        "steps": [{"title": "看目录",
                   "tool_id": "project.list_directory",
                   "arguments": {"path": "{path}"}}],
        "acceptance": ["产出齐全"],
    }
    data.update(overrides)
    return data


class SchedulerRevalidationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "agent_state.sqlite3"
        self.scheduler = AgentScheduler(self.db)
        self.calls = []

    def tearDown(self):
        self._tmp.cleanup()

    def _runner(self, job):
        self.calls.append(job.job_id)
        return {"status": "completed", "summary": "ok"}

    def _add(self, job_id="job-1", **kwargs):
        kwargs.setdefault("interval_seconds", 3600)
        return self.scheduler.add_job(
            name="巡检", goal="查看项目结构",
            tool_id="project.list_directory",
            arguments={"path": ""}, job_id=job_id,
            run_immediately=True, now=NOW, **kwargs)

    def _tamper(self, job_id, **fields):
        assignments = ", ".join(f"{key}=?" for key in fields)
        with closing(sqlite3.connect(self.db)) as db:
            db.execute(
                f"UPDATE scheduled_jobs SET {assignments} "
                "WHERE job_id=?", (*fields.values(), job_id))
            db.commit()

    def test_valid_job_still_executes(self):
        self._add()
        outcomes = self.scheduler.tick(self._runner, now=NOW)
        self.assertEqual([o.status for o in outcomes], ["completed"])
        self.assertEqual(self.calls, ["job-1"])

    def test_tampered_definitions_never_execute(self):
        cases = [
            ("tool_id", {"tool_id": "code.run"}),
            ("tool_id_write", {"tool_id": "project.write_text"}),
            ("interval_below_min", {"interval_seconds": 1}),
            ("interval_bool", {"interval_seconds": True}),
            ("schedule_type", {"schedule_type": "cron"}),
            ("interval_with_daily", {"daily_time": "03:00"}),
            ("arguments_list", {"arguments_json": "[]"}),
            ("arguments_bad_json", {"arguments_json": "{oops"}),
            ("arguments_huge", {"arguments_json": json.dumps(
                {"path": "x" * 2000})}),
            ("arguments_deep", {"arguments_json":
                                 '{"a":' * 50 + "1" + "}" * 50}),
            ("name_huge", {"name": "x" * 500}),
            ("next_run_corrupt", {"next_run_at": "not-a-time"}),
        ]
        for index, (label, fields) in enumerate(cases):
            with self.subTest(label=label):
                job_id = f"job-{index}"
                self._add(job_id)
                self._tamper(job_id, **fields)
                outcomes = self.scheduler.tick(self._runner, now=NOW)
                self.assertEqual(len(outcomes), 1)
                self.assertEqual(outcomes[0].status, "failed")
                self.assertTrue(outcomes[0].alert_created)
                self.assertNotIn(job_id, self.calls)
                job = self.scheduler.get_job(job_id)
                self.assertFalse(job.enabled)
                # 已禁用：下一格不再重复告警/执行
                self.assertEqual(
                    self.scheduler.tick(self._runner, now=NOW), [])
        alerts = self.scheduler.alerts(unacknowledged_only=True,
                                       limit=100)
        self.assertEqual(len(alerts), len(cases))
        runs = self.scheduler.recent_runs(limit=100)
        self.assertTrue(all(r.status == "failed" for r in runs))

    def test_tampered_daily_job_rejected(self):
        self.scheduler.add_job(
            name="每日", goal="查看项目结构",
            tool_id="project.list_directory", arguments={"path": ""},
            daily_time="03:00", job_id="job-daily",
            run_immediately=True, now=NOW)
        self._tamper("job-daily", daily_time="03:00\n")
        outcomes = self.scheduler.tick(self._runner, now=NOW)
        self.assertEqual(outcomes[0].status, "failed")
        self.assertEqual(self.calls, [])

    def test_add_job_rejects_bad_arguments_and_daily(self):
        with self.assertRaises(ValueError):
            self.scheduler.add_job(
                name="x", goal="y", tool_id="project.list_directory",
                arguments=["path"], interval_seconds=3600, now=NOW)
        with self.assertRaises(ValueError):
            self.scheduler.add_job(
                name="x", goal="y", tool_id="project.list_directory",
                arguments={"path": "x" * 2000},
                interval_seconds=3600, now=NOW)
        with self.assertRaises(ValueError):
            self.scheduler.add_job(
                name="x", goal="y", tool_id="project.list_directory",
                daily_time="03:00\n", now=NOW)

    def test_tick_cap_bounds_due_jobs(self):
        for index in range(105):
            self._add(f"job-{index:03d}")
        first = self.scheduler.tick(self._runner, now=NOW)
        self.assertEqual(len(first), 100)
        second = self.scheduler.tick(self._runner, now=NOW)
        self.assertEqual(len(second), 5)

    def test_tick_cap_bounds_runner_adding_jobs(self):
        self._add("job-seed")
        counter = [0]

        def runner(job):
            counter[0] += 1
            self._add(f"job-spawn-{counter[0]:03d}")
            return {"status": "completed", "summary": "ok"}

        outcomes = self.scheduler.tick(runner, now=NOW)
        self.assertEqual(len(outcomes), 100)


class AutomationRuleFixTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data = self.root / "data"
        self.data.mkdir(parents=True)
        self.db = self.data / "agent_state.sqlite3"
        self.engine = RuleEngine(self.db, root=self.root,
                                 data_dir=self.data)

    def tearDown(self):
        self._tmp.cleanup()

    def _tamper_params(self, rule_id, params):
        with closing(sqlite3.connect(self.db)) as db:
            db.execute(
                "UPDATE automation_rules SET params_json=? "
                "WHERE rule_id=?",
                (json.dumps(params, ensure_ascii=False), rule_id))
            db.commit()

    def test_tick_executes_normalized_params(self):
        # 库中 params 缺 severity、message 带空白：规范化默认值/
        # strip 后执行，而不是用原值 KeyError 失败。
        rule = self.engine.add_rule(
            "空闲通知", "queue_idle", "notify_alert",
            params={"message": "hi"}, now=NOW)
        self._tamper_params(rule.rule_id, {"message": "  hi  "})
        results = self.engine.tick(now=NOW)
        self.assertEqual(results[0]["status"], "executed")

        rule2 = self.engine.add_rule(
            "空闲入队", "queue_idle", "enqueue_task",
            params={"payload": "查看项目结构"}, now=NOW)
        self._tamper_params(rule2.rule_id, {
            "payload": "  查看项目结构  ", "title": "  标题  "})
        results = self.engine.tick(now=NOW + timedelta(hours=2))
        executed = [r for r in results if r["name"] == "空闲入队"]
        self.assertEqual(executed[0]["status"], "executed")
        tasks = TaskQueue(self.db).list_tasks()
        self.assertEqual(tasks[0].payload, "查看项目结构")
        self.assertEqual(tasks[0].title, "标题")

    def test_detect_exception_does_not_kill_tick(self):
        self.engine.add_rule(
            "坏检测", "queue_idle", "notify_alert",
            params={"message": "a"}, now=NOW)
        self.engine.add_rule(
            "好规则", "schedule", "notify_alert",
            condition={"daily_at": "03:00"},
            params={"message": "b"}, now=NOW)
        original = self.engine._detect

        def flaky(rule, now):
            if rule.name == "坏检测":
                raise RuntimeError("boom")
            return original(rule, now)

        with mock.patch.object(self.engine, "_detect", flaky):
            results = self.engine.tick(now=NOW)
            again = self.engine.tick(now=NOW)
        statuses = {r["name"]: r["status"] for r in results}
        self.assertEqual(statuses["坏检测"], "detect_failed")
        self.assertEqual(statuses["好规则"], "executed")
        self.assertEqual(
            {r["name"]: r["status"] for r in again}["坏检测"],
            "detect_failed")
        # detect_failed 同日只落一条执行记录，防刷屏
        failures = [e for e in self.engine.executions(limit=50)
                    if e["status"] == "detect_failed"]
        self.assertEqual(len(failures), 1)

    def test_enqueue_payload_route_screening(self):
        for payload in (
                "生成报告", "请生成报告汇总一下", "出报告",
                "运行代码：print(1)", "执行代码 print(1)",
                "跑代码：x=1", "run code: print(1)",
                "抓取 https://example.com", "打开网页看看",
                "fetch https://example.com", "跑测试 tests/test_x.py"):
            with self.subTest(payload=payload):
                with self.assertRaises(RuleError):
                    validate_action("enqueue_task",
                                    {"payload": payload})
        for payload in ("查看项目结构", "读取 README.md",
                        "搜索包含 Guardian 的文件"):
            validate_action("enqueue_task", {"payload": payload})

    def _insert_failed_chat(self, task_id, source):
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS agent_tasks (
                    task_id TEXT PRIMARY KEY, source TEXT NOT NULL,
                    goal TEXT NOT NULL, routed_agent TEXT,
                    executor_agent TEXT, tool_id TEXT,
                    status TEXT NOT NULL, verdict TEXT,
                    summary TEXT NOT NULL, output_preview TEXT NOT NULL,
                    audit_id TEXT, created_at TEXT NOT NULL)""")
            db.execute(
                "INSERT INTO agent_tasks VALUES "
                "(?,?,?,'commander','engineering',NULL,'failed',"
                "NULL,'boom','','',?)",
                (task_id, source, "查看项目结构", NOW.isoformat()))
            db.commit()

    def _insert_failed_queue(self, queue_id, source):
        TaskQueue(self.db)  # 建表
        with closing(sqlite3.connect(self.db)) as db:
            db.execute(
                "INSERT INTO task_queue (queue_id, title, payload, "
                "status, source, created_at, updated_at, "
                "finished_at) VALUES (?,?,?,'failed',?,?,?,?)",
                (queue_id, "t", "查看项目结构", source,
                 NOW.isoformat(), NOW.isoformat(), NOW.isoformat()))
            db.commit()

    def test_task_failed_ignores_rule_produced_failures(self):
        self.engine.add_rule(
            "失败通知", "task_failed", "notify_alert",
            params={"message": "有任务失败"}, cooldown_seconds=60,
            now=NOW)
        # 规则自产：队列 source=rule:* 失败 + 其执行落
        # agent_tasks source=queue 失败，均不触发（防自循环）。
        self._insert_failed_queue("q-rule", "rule:rule-abc")
        self._insert_failed_chat("chat-queue", "queue")
        self._insert_failed_chat("chat-sched", "schedule:job-1")
        self.assertEqual(self.engine.tick(now=NOW), [])
        # 真实对话失败触发
        self._insert_failed_chat("chat-real", "chat")
        results = self.engine.tick(now=NOW + timedelta(minutes=2))
        self.assertEqual(results[0]["status"], "executed")
        # 同事件水位：不重复触发
        self.assertEqual(
            self.engine.tick(now=NOW + timedelta(hours=2)), [])

    def test_task_failed_queue_failure_not_double_counted(self):
        self.engine.add_rule(
            "失败通知", "task_failed", "notify_alert",
            params={"message": "有任务失败"}, cooldown_seconds=60,
            now=NOW)
        # 用户队列任务失败：queue 键触发一次；其 agent_tasks
        # source=queue 记录不能再以 chat 键触发第二次。
        self._insert_failed_queue("q-user", "chat")
        self._insert_failed_chat("chat-q", "queue")
        first = self.engine.tick(now=NOW)
        self.assertEqual(first[0]["status"], "executed")
        self.assertTrue(first[0]["event_key"].startswith("queue:"))
        self.assertEqual(
            self.engine.tick(now=NOW + timedelta(hours=2)), [])

    def test_fullmatch_rejects_trailing_newline(self):
        with self.assertRaises(RuleError):
            validate_condition("alert_raised", {"source": "health\n"})
        with self.assertRaises(RuleError):
            validate_condition("schedule", {"daily_at": "03:00\n"})
        with self.assertRaises(RuleError):
            validate_action("generate_report", {
                "output_path": "data/reports/x.md\n"})
        validate_condition("schedule", {"daily_at": "03:00"})
        validate_action("generate_report",
                        {"output_path": "data/reports/x.md"})

    def test_executions_limit_type(self):
        for bad in ("10", 10.0, True, None, 0, 201):
            with self.subTest(limit=bad):
                with self.assertRaises(RuleError):
                    self.engine.executions(limit=bad)
        self.assertEqual(self.engine.executions(limit=10), [])


class SkillPluginFixTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_render_param_type_and_length(self):
        skill = parse_skill(_skill_data())
        for bad in ({"path": 123}, {"path": None},
                    {"path": "x" * 1001}, {"unknown": "x"}):
            with self.subTest(params=bad):
                with self.assertRaises(SkillError):
                    render_arguments(skill, bad)
        with self.assertRaises(SkillError):
            render_arguments(skill, ["path"])
        self.assertEqual(render_arguments(skill, {"path": "docs"}),
                         [{"path": "docs"}])

    def test_placeholder_and_argument_limits(self):
        with self.assertRaises(SkillError):  # 单值占位符过多
            parse_skill(_skill_data(steps=[{
                "title": "t", "tool_id": "project.list_directory",
                "arguments": {"path": "{path}" * 17}}]))
        with self.assertRaises(SkillError):  # arguments 字符串总长
            parse_skill(_skill_data(steps=[{
                "title": "t", "tool_id": "project.grep_files",
                "arguments": {"query": "x" * 1500,
                              "path": "y" * 600}}]))
        with self.assertRaises(SkillError):  # 参数名尾随换行
            parse_skill(_skill_data(parameters={"path\n": "src"}))

    def test_render_amplification_cap(self):
        skill = parse_skill(_skill_data(steps=[{
            "title": "t", "tool_id": "project.list_directory",
            "arguments": {"path": "{path}" * 16}}]))
        with self.assertRaises(SkillError):
            render_arguments(skill, {"path": "x" * 1000})
        many_steps = parse_skill(_skill_data(steps=[{
            "title": f"t{i}", "tool_id": "project.list_directory",
            "arguments": {"path": "{path}" * 4}}
            for i in range(8)]))
        with self.assertRaises(SkillError):  # 总长放大
            render_arguments(many_steps, {"path": "x" * 300})

    def test_load_skills_deep_json_symlink_and_count(self):
        folder = self.root / "skills"
        folder.mkdir()
        (folder / "deep.json").write_text(
            "[" * 5000 + "]" * 5000, encoding="utf-8")
        with self.assertRaises(SkillError):
            load_skills(folder)
        (folder / "deep.json").unlink()

        outside = self.root / "outside.json"
        outside.write_text(json.dumps(_skill_data()),
                           encoding="utf-8")
        try:
            (folder / "linked.json").symlink_to(outside)
        except OSError:
            self.skipTest("symlink not available")
        with self.assertRaises(SkillError):
            load_skills(folder)
        (folder / "linked.json").unlink()

        for index in range(65):
            (folder / f"s{index:02d}.json").write_text(
                "{}", encoding="utf-8")
        with self.assertRaises(SkillError):
            load_skills(folder)

    def test_plugins_deep_json_and_state_limits(self):
        folder = self.root / "plugins"
        folder.mkdir()
        (folder / "deep.json").write_text(
            "[" * 5000 + "]" * 5000, encoding="utf-8")
        with self.assertRaises(PluginError):
            load_plugins(folder)

        data = self.root / "data"
        data.mkdir()
        state = data / "plugin_state.json"
        state.write_text("[" * 5000 + "]" * 5000, encoding="utf-8")
        with self.assertRaises(PluginError):
            load_enabled(data)
        state.write_text(json.dumps(
            {"enabled": [f"plugin_{i}" for i in range(257)]}),
            encoding="utf-8")
        with self.assertRaises(PluginError):
            load_enabled(data)
        state.write_text(json.dumps({"enabled": ["abc\n"]}),
                         encoding="utf-8")
        with self.assertRaises(PluginError):
            load_enabled(data)
        state.write_text("x" * (64 * 1024 + 1), encoding="utf-8")
        with self.assertRaises(PluginError):
            load_enabled(data)
        state.write_text(json.dumps({"enabled": ["text_tools"]}),
                         encoding="utf-8")
        self.assertEqual(load_enabled(data),
                         frozenset({"text_tools"}))


class ConversationFixTests(unittest.TestCase):
    def test_from_state_bad_types_degrade(self):
        ctx = ConversationContext.from_state("s1", {
            "last_path": 123, "last_goal": ["查看"],
            "last_query": "Guardian", "last_status": None,
            "pending_clarification": "nope", "turn_count": "5"})
        self.assertIsNone(ctx.last_path)
        self.assertIsNone(ctx.last_goal)
        self.assertEqual(ctx.last_query, "Guardian")
        self.assertIsNone(ctx.pending_clarification)
        self.assertEqual(ctx.turn_count, 0)

        ctx = ConversationContext.from_state("s1", {
            "last_goal": "x" * 5000, "turn_count": True,
            "pending_clarification": {
                "kind": "file_path", "question": "哪个？",
                "original_text": "读取文件",
                "remaining_segments": "查看项目结构"}})
        self.assertIsNone(ctx.last_goal)
        self.assertEqual(ctx.turn_count, 0)
        self.assertIsNone(ctx.pending_clarification)

        ctx = ConversationContext.from_state("s1", {
            "turn_count": 7,
            "pending_clarification": {
                "kind": "file_path", "question": "哪个？",
                "original_text": "读取文件",
                "remaining_segments": ["查看项目结构"],
                "evil": "drop-me"}})
        self.assertEqual(ctx.turn_count, 7)
        self.assertEqual(
            ctx.pending_clarification["remaining_segments"],
            ["查看项目结构"])
        self.assertNotIn("evil", ctx.pending_clarification)

        self.assertEqual(
            ConversationContext.from_state("s1", "junk").turn_count, 0)

    def test_resolve_references_no_replacement_injection(self):
        ctx = ConversationContext(
            session_id="s1", last_path=r"docs\g<0>.md",
            last_query=r"\g<9>\1")
        resolved, _, clarification = resolve_references(
            "读取那个文件", ctx)
        self.assertIsNone(clarification)
        self.assertIn(r"docs\g<0>.md", resolved)
        resolved, _, _ = resolve_references("搜索刚才的关键词", ctx)
        self.assertIn(r"\g<9>\1", resolved)
        ctx.last_path = "a\\1.md"
        resolved, _, _ = resolve_references("读取它", ctx)
        self.assertIn(r"a\1.md", resolved)
        ctx.last_path = "trailing\\"
        resolved, _, _ = resolve_references("读取那个文件", ctx)
        self.assertIn("trailing\\", resolved)

    def test_validate_session_id_fullmatch(self):
        for bad in ("abc\n", "", "a b", 123, None, "x" * 65):
            with self.subTest(session_id=bad):
                with self.assertRaises(ValueError):
                    ConversationStore.validate_session_id(bad)
        self.assertEqual(
            ConversationStore.validate_session_id("abc-1_X"),
            "abc-1_X")

    def test_store_load_tampered_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ConversationStore(Path(tmp) / "state.sqlite3")
            with closing(sqlite3.connect(store.db_path)) as db:
                db.execute(
                    "INSERT INTO chat_sessions VALUES (?,?,?,?)",
                    ("s1", json.dumps({
                        "last_path": {"evil": 1},
                        "last_goal": "查看项目结构",
                        "turn_count": -3}),
                     NOW.isoformat(), NOW.isoformat()))
                db.commit()
            ctx = store.load("s1")
            self.assertIsNone(ctx.last_path)
            self.assertEqual(ctx.last_goal, "查看项目结构")
            self.assertEqual(ctx.turn_count, 0)


class AgentChatFixTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data = Path(self._tmp.name) / "data"

    def tearDown(self):
        self._tmp.cleanup()

    def _service(self):
        return build_chat_service(
            root=ROOT, data_dir=self.data,
            registry_path=ROOT / "config" / "agents.json")

    def test_route_and_handle_non_string(self):
        for bad in (None, 123, ["查看"], b"hi", True):
            with self.subTest(value=bad):
                with self.assertRaises(ValueError):
                    route_task(bad)
        service = self._service()
        for bad in (None, 123, ["查看"]):
            with self.subTest(value=bad):
                with self.assertRaises(ValueError):
                    service.handle_text(bad)
                with self.assertRaises(ValueError):
                    service.handle_text(bad, source="queue")

    def test_path_regex_linear_and_still_matches(self):
        for pattern in (agent_chat._PATH_RE, conversation._PATH_RE):
            for text in ("a/" * 20000 + "!", "a" * 50000,
                         "a." * 20000 + "!", "ab-" * 20000):
                start = time.perf_counter()
                self.assertIsNone(pattern.search(text))
                self.assertLess(time.perf_counter() - start, 2.0)
        routed = route_task("读取 docs/AGENT_RUNTIME.md")
        self.assertEqual(routed.arguments["path"],
                         "docs/AGENT_RUNTIME.md")
        routed = route_task("读取 src/xg_platform/agent_chat.py")
        self.assertEqual(routed.arguments["path"],
                         "src/xg_platform/agent_chat.py")
        routed = route_task("解析 a.b.md")
        self.assertEqual(routed.arguments["path"], "a.b.md")
        start = time.perf_counter()
        route_task("查看 " + "a/" * 1900)
        self.assertLess(time.perf_counter() - start, 2.0)

    def test_last_goal_repeat_no_infinite_recursion(self):
        service = self._service()
        service.context.last_goal = "再来一次"
        reply = service.handle_text("再来一次")
        self.assertEqual(reply.status, "needs_clarification")

        service.context.last_goal = 123
        reply = service.handle_text("再来一次")
        self.assertEqual(reply.status, "needs_clarification")

        # 否定后段自引用重复：深度上限兜底，不无限递归
        service.context.last_goal = "不要查看项目结构，再来一次"
        service.context.pending_clarification = None
        reply = service.handle_text("再来一次")
        self.assertIn("嵌套过深", reply.summary)


if __name__ == "__main__":
    unittest.main()
