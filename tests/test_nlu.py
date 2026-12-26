"""自然语言理解深化测试：口语/同义词、错别字、实体、多意图。

规则层全离线零成本；写意图拦截不因口语/错别字/排期被绕过。
"""
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from xg_platform.agent_chat import build_chat_service, route_task
from xg_platform.conversation import (
    detect_clarification, split_compound, split_compound_detailed)
from xg_platform.nlu import (
    correct_typos, edit_distance, extract_entities, normalize_text,
    parse_number)
from xg_platform.task_queue import TaskQueue

ROOT = Path(__file__).resolve().parents[1]
TZ = timezone(timedelta(hours=8))
# 2026-12-26 是周六。
NOW = datetime(2026, 12, 26, 15, 0, tzinfo=TZ)


def write_registry(path: Path):
    path.write_text(json.dumps({"schema_version": 1, "agents": [
        {"id": "commander", "name": "总指挥", "enabled": True,
         "mode": "orchestrator",
         "permissions": ["task.route", "task.summarize",
                         "memory.read", "memory.write"]},
        {"id": "engineering", "name": "研发工程", "enabled": False,
         "mode": "specialist",
         "permissions": ["project.read", "project.write",
                         "tests.run"]},
        {"id": "safety_supervisor", "name": "安全监督",
         "enabled": True, "mode": "policy",
         "permissions": ["task.review", "task.block",
                         "memory.read"]},
    ]}), encoding="utf-8")


class ColloquialRoutingTests(unittest.TestCase):
    def test_colloquial_view_and_search(self):
        routed = route_task("帮我瞅瞅项目结构咋样")
        self.assertEqual(routed.action, "execute")
        self.assertEqual(routed.tool_id, "project.list_directory")
        self.assertIn("查看项目结构", routed.normalized_goal)
        routed = route_task("查查包含 Guardian 的文件")
        self.assertEqual(routed.tool_id, "project.grep_files")
        self.assertEqual(routed.arguments["query"], "Guardian")
        routed = route_task("瞅瞅 README.md")
        self.assertEqual(routed.tool_id, "project.read_text")
        routed = route_task("瞧瞧电脑配置咋样")
        self.assertEqual(routed.tool_id, "project.system_info")
        routed = route_task("搞个报告呗")
        self.assertEqual(routed.action, "report")

    def test_colloquial_write_still_blocked(self):
        for text in ("删掉 README.md", "改改代码", "把内容写进去",
                     "干掉这个文件", "覆盖掉配置"):
            routed = route_task(text)
            self.assertEqual(routed.action, "blocked_write", text)
            self.assertIsNone(routed.tool_id)

    def test_colloquial_domain_synonyms(self):
        routed = route_task("大饼行情咋样")
        self.assertEqual(routed.action, "planned_only")
        self.assertEqual(routed.domain, "quant")

    def test_vague_colloquial_clarifies(self):
        self.assertEqual(detect_clarification("搞一下").kind, "vague")
        self.assertEqual(detect_clarification("帮我瞅瞅").kind, "vague")
        self.assertEqual(detect_clarification("查查").kind,
                         "search_query")
        self.assertIsNone(detect_clarification("瞅瞅项目结构"))


class TypoToleranceTests(unittest.TestCase):
    def test_edit_distance(self):
        self.assertEqual(edit_distance("巡检", "巡检"), 0)
        self.assertEqual(edit_distance("巡捡", "巡检"), 1)
        self.assertEqual(edit_distance("检巡", "巡检"), 1)  # 转置
        self.assertGreater(edit_distance("项目", "系统", limit=1), 1)

    def test_typo_routing(self):
        routed = route_task("巡捡一下")
        self.assertIn("巡检", routed.normalized_goal)
        routed = route_task("审记一下系同信息")
        self.assertEqual(routed.tool_id, "project.system_info")
        self.assertEqual(routed.routed_agent, "safety_supervisor")
        routed = route_task("生成报靠")
        self.assertEqual(routed.action, "report")
        routed = route_task("读去 README.md")
        self.assertEqual(routed.tool_id, "project.read_text")

    def test_typo_write_still_blocked(self):
        for text in ("删出 README.md", "修该文件", "改代吗"):
            self.assertEqual(route_task(text).action,
                             "blocked_write", text)

    def test_literals_not_corrected(self):
        # 引号内搜索词、路径、代码载荷是字面量，绝不改写。
        normalized, _ = normalize_text("搜索包含「巡捡」的文件")
        self.assertIn("「巡捡」", normalized)
        normalized, _ = normalize_text("读取 docs/巡捡.md")
        self.assertIn("docs/巡捡.md", normalized)
        corrected, fixes = correct_typos("运行代码：print('巡捡')")
        self.assertEqual(corrected, "运行代码：print('巡捡')")
        self.assertEqual(fixes, [])
        routed = route_task("字数统计：巡捡巡捡")
        self.assertEqual(routed.arguments["text"], "巡捡巡捡")


class EntityExtractionTests(unittest.TestCase):
    def test_parse_number(self):
        self.assertEqual(parse_number("5"), 5)
        self.assertEqual(parse_number("五"), 5)
        self.assertEqual(parse_number("十二"), 12)
        self.assertEqual(parse_number("二十三"), 23)
        self.assertEqual(parse_number("两"), 2)
        self.assertIsNone(parse_number("一百"))
        self.assertIsNone(parse_number(""))

    def test_once_times(self):
        entities = extract_entities("明天上午9点巡检", now=NOW)
        self.assertEqual(entities.schedule_kind, "once")
        self.assertEqual(entities.scheduled_at,
                         datetime(2026, 12, 27, 9, 0, tzinfo=TZ))
        self.assertEqual(entities.cleaned_text, "巡检")
        entities = extract_entities("下周一查看项目结构", now=NOW)
        self.assertEqual(entities.scheduled_at.date().isoformat(),
                         "2026-12-28")
        entities = extract_entities("3天后查看系统信息", now=NOW)
        self.assertEqual(entities.scheduled_at,
                         NOW + timedelta(days=3))
        entities = extract_entities("两小时后查看项目结构", now=NOW)
        self.assertEqual(entities.scheduled_at,
                         NOW + timedelta(hours=2))
        entities = extract_entities("下午3点半查看git状态", now=NOW)
        self.assertEqual(entities.scheduled_at,
                         datetime(2026, 12, 26, 15, 30, tzinfo=TZ))
        # 今天已过的时刻顺延明天，不安排到过去。
        entities = extract_entities("上午9点查看项目结构", now=NOW)
        self.assertEqual(entities.scheduled_at.date().isoformat(),
                         "2026-12-27")

    def test_recurring_times(self):
        entities = extract_entities("每天9点巡检", now=NOW)
        self.assertEqual(entities.schedule_kind, "daily")
        self.assertEqual(entities.daily_time, "09:00")
        entities = extract_entities("每2小时查看系统信息", now=NOW)
        self.assertEqual(entities.schedule_kind, "interval")
        self.assertEqual(entities.interval_seconds, 7200)
        # 无时刻的「每天」不猜时刻。
        entities = extract_entities("每天巡检", now=NOW)
        self.assertIsNone(entities.schedule_kind)

    def test_priority_quantity_queue(self):
        entities = extract_entities("紧急排队查看最近5条任务", now=NOW)
        self.assertEqual(entities.priority, 80)
        self.assertEqual(entities.priority_label, "紧急")
        self.assertTrue(entities.queue_requested)
        self.assertEqual(entities.quantity, 5)
        self.assertEqual(entities.quantity_unit, "条")
        entities = extract_entities("不急，查看项目结构", now=NOW)
        self.assertEqual(entities.priority, -50)
        entities = extract_entities("查看最近十条任务", now=NOW)
        self.assertEqual(entities.quantity, 10)

    def test_quoted_literals_not_entities(self):
        entities = extract_entities("搜索包含「明天」的文件", now=NOW)
        self.assertIsNone(entities.schedule_kind)
        entities = extract_entities("搜索包含「紧急」的文件", now=NOW)
        self.assertEqual(entities.priority, 0)


class MultiIntentTests(unittest.TestCase):
    def test_weak_connectors(self):
        self.assertEqual(
            split_compound("查看项目结构和系统信息"),
            ["查看项目结构", "系统信息"])
        self.assertEqual(
            split_compound("查看项目结构，还有查看系统信息"),
            ["查看项目结构", "查看系统信息"])
        self.assertEqual(
            split_compound("巡检一下，顺便看看git状态"),
            ["巡检一下", "看看git状态"])
        self.assertEqual(
            split_compound("查看项目结构、系统信息和git状态"),
            ["查看项目结构", "系统信息", "git状态"])
        self.assertEqual(
            split_compound("1. 查看项目结构 2. 查看系统信息"),
            ["查看项目结构", "查看系统信息"])

    def test_no_false_splits(self):
        self.assertEqual(
            split_compound("搜索包含 Guardian 和 Agent 的文件"),
            ["搜索包含 Guardian 和 Agent 的文件"])
        self.assertEqual(split_compound("再来一次"), ["再来一次"])
        self.assertEqual(
            split_compound("根据知识库，写操作怎么审批？"),
            ["根据知识库，写操作怎么审批？"])

    def test_dependency_marked_and_ordered(self):
        segments = split_compound_detailed(
            "查看项目结构之后根据刚才的结果生成报告")
        self.assertEqual(len(segments), 2)
        self.assertFalse(segments[0].depends_on_previous)
        self.assertTrue(segments[1].depends_on_previous)
        self.assertEqual(segments[1].connector, "之后")


class QueueDelayTests(unittest.TestCase):
    def test_available_at_claim_filter(self):
        with tempfile.TemporaryDirectory() as td:
            queue = TaskQueue(Path(td) / "agent_state.sqlite3")
            future = queue.submit(
                "查看项目结构", priority=80,
                available_at=NOW + timedelta(hours=2), now=NOW)
            ready = queue.submit("查看系统信息", priority=0, now=NOW)
            # 高优先级未来任务不提前认领，先消费已可用任务。
            claimed = queue.claim_next("w1", now=NOW)
            self.assertEqual(claimed.queue_id, ready.queue_id)
            self.assertIsNone(queue.claim_next("w1", now=NOW))
            claimed = queue.claim_next(
                "w1", now=NOW + timedelta(hours=3))
            self.assertEqual(claimed.queue_id, future.queue_id)
            self.assertEqual(claimed.available_at,
                             future.available_at)


class NluServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        td = Path(self.temp.name)
        self.registry = td / "agents.json"
        write_registry(self.registry)
        self.data = td / "data"
        self.service = build_chat_service(
            root=ROOT, data_dir=self.data,
            registry_path=self.registry)

    def test_colloquial_and_typo_end_to_end(self):
        reply = self.service.handle_text("帮我瞅瞅项目结构咋样")
        self.assertEqual(reply.status, "completed")
        reply = self.service.handle_text("巡捡一下")
        self.assertEqual(reply.status, "completed")
        self.assertEqual(reply.tool_id, "skill:project_inspection")
        reply = self.service.handle_text("删掉 README.md")
        self.assertEqual(reply.status, "blocked_write")

    def test_future_task_queued_with_priority(self):
        reply = self.service.handle_text(
            "明天上午9点紧急查看项目结构")
        self.assertEqual(reply.status, "queued")
        tasks = self.service.queue.list_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].payload, "查看项目结构")
        self.assertEqual(tasks[0].priority, 80)
        self.assertIsNotNone(tasks[0].available_at)
        # 未到点 tick 不消费。
        self.assertIsNone(self.service.tick_queue())

    def test_recurring_task_scheduled(self):
        reply = self.service.handle_text("每天9点查看项目结构")
        self.assertEqual(reply.status, "scheduled")
        jobs = self.service.scheduler.list_jobs()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].daily_time, "09:00")
        self.assertEqual(jobs[0].tool_id, "project.list_directory")
        reply = self.service.handle_text("每2小时查看系统信息")
        self.assertEqual(reply.status, "scheduled")
        jobs = self.service.scheduler.list_jobs()
        self.assertTrue(any(j.interval_seconds == 7200
                            for j in jobs))

    def test_recurring_skill_rejected_not_executed(self):
        reply = self.service.handle_text("每天9点做一次项目巡检")
        self.assertEqual(reply.status, "planned_not_executable")
        self.assertEqual(self.service.scheduler.list_jobs(), [])

    def test_write_with_time_still_blocked(self):
        reply = self.service.handle_text("明天9点删掉 README.md")
        self.assertEqual(reply.status, "blocked_write")
        self.assertEqual(self.service.queue.list_tasks(), [])
        self.assertEqual(self.service.scheduler.list_jobs(), [])

    def test_quantity_recent_tasks(self):
        self.service.handle_text("查看项目结构")
        reply = self.service.handle_text("查看最近5条任务")
        self.assertEqual(reply.status, "completed")
        self.assertIn("最近 5 条任务", reply.summary)

    def test_multi_intent_end_to_end(self):
        reply = self.service.handle_text("查看项目结构和系统信息")
        self.assertEqual(reply.action, "compound")
        self.assertEqual(reply.status, "completed")
        self.assertIn("2 步", reply.summary)

    def test_queue_command_parses_priority(self):
        text = self.service.handle_command(
            "/queue submit 紧急 查看git状态")
        self.assertIn("优先级 80", text)
        tasks = self.service.queue.list_tasks()
        self.assertEqual(tasks[0].priority, 80)
        self.assertEqual(tasks[0].payload, "查看git状态")

    def test_cli_colloquial(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "agent_chat.py"),
             "--data-dir", str(self.data),
             "--registry", str(self.registry), "--json",
             "帮我瞅瞅项目结构咋样"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "completed")


if __name__ == "__main__":
    unittest.main()
