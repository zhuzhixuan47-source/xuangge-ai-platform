"""安全审计 R6 B路回归：automation chain。

并发原子认领、入队 NLU/route 白名单、自循环、陈旧事件、
状态损坏 fail-closed、名称碰撞、事件按序消费、DoS、终端
注入、报告 pending_approval。全离线、零成本；sqlite closing。
"""
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from xg_platform import automation_rules as ar
from xg_platform.automation_rules import (
    RuleEngine, RuleError, format_rules, validate_action)
from xg_platform.observability import AlertStore
from xg_platform.task_queue import TaskQueue

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)


class R6BTests(unittest.TestCase):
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

    def _notify(self, name, event, condition=None, engine=None,
                **kw):
        return (engine or self.engine).add_rule(
            name, event, "notify_alert", condition=condition or {},
            params={"message": f"{name}触发"},
            cooldown_seconds=kw.pop("cooldown_seconds", 60),
            now=kw.pop("now", NOW), **kw)

    def _sql(self, statement, params=()):
        with closing(sqlite3.connect(self.db)) as db:
            db.execute(statement, params)
            db.commit()

    def _insert_execution(self, execution_id, rule_id, at, *,
                          status="executed", chain_depth=0,
                          chain_id=None, event_key="k"):
        self._sql(
            "INSERT INTO rule_executions (execution_id, rule_id, "
            "at, event_type, event_key, action_type, status, "
            "detail, chain_id, chain_depth, parent_execution_id) "
            "VALUES (?,?,?,'queue_idle',?,'notify_alert',?,"
            "'上游',?,?,NULL)",
            (execution_id, rule_id, at.isoformat(), event_key,
             status, chain_id or execution_id, chain_depth))

    # ------------------------------------------------------ H 并发认领
    def test_concurrent_tick_atomic_claim_daily_and_cooldown(self):
        calls = []
        lock = threading.Lock()

        def runner(rule, event_key, detail):
            with lock:
                calls.append(rule.rule_id)
            time.sleep(0.05)
            return "ok"

        engines = [RuleEngine(self.db, root=self.root,
                              data_dir=self.data,
                              action_runner=runner)
                   for _ in range(4)]
        engines[0].add_rule(
            "并发规则", "queue_idle", "notify_alert",
            params={"message": "x"}, cooldown_seconds=3600,
            daily_limit=1, now=NOW)
        barrier = threading.Barrier(4)
        all_results = []

        def work(engine):
            barrier.wait(timeout=10)
            all_results.extend(engine.tick(now=NOW))

        threads = [threading.Thread(target=work, args=(e,))
                   for e in engines]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        executed = [r for r in all_results
                    if r["status"] == "executed"]
        self.assertEqual(len(executed), 1, all_results)
        self.assertEqual(len(calls), 1)
        rows = self.engine.executions(limit=50)
        self.assertEqual(
            len([r for r in rows if r["status"] == "executed"]), 1)
        self.assertEqual(
            len([r for r in rows if r["status"] == "pending"]), 0)

    def test_pending_crash_no_replay_and_reaped_unknown(self):
        calls = []
        engine = RuleEngine(
            self.db, root=self.root, data_dir=self.data,
            action_runner=lambda *a: calls.append(a) or "ok")
        rule = self._notify("崩溃规则", "queue_idle", engine=engine)
        # 模拟认领后崩溃：pending 账本 + 水位已落盘，动作未 finalize。
        key = f"idle:empty:{NOW.date().isoformat()}"
        self._insert_execution(
            "exec-pending1", rule.rule_id, NOW, status="pending",
            event_key=key)
        self._sql(
            "UPDATE automation_rules SET last_event_key=?, "
            "last_triggered_at=? WHERE rule_id=?",
            (key, NOW.isoformat(), rule.rule_id))
        self.assertEqual(engine.tick(now=NOW), [])
        self.assertEqual(calls, [])
        # 超时转 unknown，仍不重放同一事件。
        self.assertEqual(
            engine.tick(now=NOW + timedelta(hours=7)), [])
        self.assertEqual(calls, [])
        statuses = [r["status"] for r in engine.executions()]
        self.assertIn("unknown", statuses)

    def test_finalize_failure_keeps_pending_no_replay(self):
        calls = []
        engine = RuleEngine(
            self.db, root=self.root, data_dir=self.data,
            action_runner=lambda *a: calls.append(a) or "ok")
        self._notify("落盘失败", "queue_idle", engine=engine)
        with mock.patch.object(engine, "_finalize",
                               return_value=False):
            results = engine.tick(now=NOW)
        self.assertEqual(results[0]["status"], "executed")
        self.assertIn("finalize 失败", results[0]["outcome"])
        self.assertEqual(
            engine.tick(now=NOW + timedelta(hours=2)), [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            [r["status"] for r in engine.executions()], ["pending"])

    # ------------------------------------------------------ M 入队白名单
    def test_enqueue_nlu_synonyms_and_special_surfaces_rejected(self):
        for payload in (
                "搞个报告", "弄个报告", "来个报告",
                "上网查 https://example.com",
                "网上查 https://example.com",
                "跑个测试 tests/test_x.py", "跑一下测试",
                "字数统计：hello", "提取关键词：hello",
                "项目巡检", "做一次项目巡检", "周报",
                "查看项目结构，然后搞个报告",
                "查看项目结构；字数统计：abc",
                "BTC 行情看看", "你好", "删掉这个文件",
                "运行代码：print(1)", "抓取 https://example.com"):
            with self.subTest(payload=payload):
                with self.assertRaises(RuleError):
                    validate_action("enqueue_task",
                                    {"payload": payload})
        for payload in ("查看项目结构", "读取 README.md",
                        "搜索包含 Guardian 的文件",
                        "解析 data/imports/input.csv",
                        "查看系统信息"):
            validate_action("enqueue_task", {"payload": payload})

    # ------------------------------------------------------ M 自循环
    def test_queue_idle_enqueue_does_not_rearm_itself(self):
        self.engine.add_rule(
            "空闲入队", "queue_idle", "enqueue_task",
            params={"payload": "查看项目结构"},
            cooldown_seconds=60, now=NOW)
        first = self.engine.tick(now=NOW)
        self.assertEqual(first[0]["status"], "executed")
        queue = TaskQueue(self.db)
        outcome = queue.tick(
            lambda task: {"status": "completed", "summary": "ok"},
            now=NOW + timedelta(minutes=1))
        self.assertEqual(outcome.status, "done")
        # 规则任务更新不改事件键：冷却过后也不自循环再入队。
        second = self.engine.tick(now=NOW + timedelta(minutes=3))
        self.assertEqual(
            [r for r in second if r["status"] == "executed"], [])
        self.assertEqual(len(queue.list_tasks()), 1)

    def test_alert_raised_ignores_rule_queue_failure_alert(self):
        self._notify("告警通知", "alert_raised")
        queue = TaskQueue(self.db)
        task = queue.submit("查看项目结构", source="rule:rule-abc",
                            now=NOW)
        store = AlertStore(self.db)
        store.raise_alert(
            source="queue", category="task_failed",
            severity="warning",
            message=f"队列任务失败 {task.queue_id}",
            dedupe_key=f"queue:{task.queue_id}", now=NOW)
        self.assertEqual(self.engine.tick(now=NOW), [])
        # 真实用户队列任务失败告警仍触发。
        user_task = queue.submit("查看系统信息", source="chat",
                                 now=NOW)
        store.raise_alert(
            source="queue", category="task_failed",
            severity="warning",
            message=f"队列任务失败 {user_task.queue_id}",
            dedupe_key=f"queue:{user_task.queue_id}", now=NOW)
        results = self.engine.tick(now=NOW + timedelta(minutes=2))
        self.assertEqual(results[0]["status"], "executed")

    # ------------------------------------------------------ M 陈旧事件
    def test_stale_chain_event_not_replayed_for_new_rule(self):
        self._insert_execution(
            "exec-old", "rule-upstream", NOW - timedelta(days=30))
        self._notify("新下游", "rule_executed",
                     {"source_rule": "rule-upstream"})
        self.assertEqual(self.engine.tick(now=NOW), [])

    def test_chain_freshness_window(self):
        self._notify("老下游", "rule_executed",
                     {"source_rule": "rule-upstream"},
                     now=NOW - timedelta(days=30))
        self._insert_execution(
            "exec-stale", "rule-upstream", NOW - timedelta(days=8))
        self.assertEqual(self.engine.tick(now=NOW), [])

    def test_reenable_does_not_replay_events_while_disabled(self):
        downstream = self._notify(
            "下游", "rule_executed", {"source_rule": "上游"},
            enabled=False)
        self._notify("上游", "queue_idle")
        first = self.engine.tick(now=NOW)
        self.assertEqual(
            {r["name"]: r["status"] for r in first},
            {"上游": "executed"})
        self.engine.set_enabled(
            downstream.rule_id, True, now=NOW + timedelta(hours=2))
        second = self.engine.tick(now=NOW + timedelta(hours=2))
        self.assertNotIn(
            "下游", [r["name"] for r in second
                     if r["status"] == "executed"])

    def test_stale_alert_before_rule_creation_not_triggered(self):
        AlertStore(self.db).raise_alert(
            source="health", category="health_check",
            severity="critical", message="旧告警",
            dedupe_key="health:old", now=NOW - timedelta(days=1))
        self._notify("告警规则", "alert_raised",
                     {"severity": "critical"})
        self.assertEqual(self.engine.tick(now=NOW), [])

    # ------------------------------------------------------ M 状态损坏
    def test_corrupt_condition_and_params_fail_closed(self):
        calls = []
        engine = RuleEngine(
            self.db, root=self.root, data_dir=self.data,
            action_runner=lambda *a: calls.append(a) or "ok")
        rule = self._notify("损坏条件", "alert_raised",
                            {"severity": "critical"}, engine=engine)
        AlertStore(self.db).raise_alert(
            source="health", category="health_check",
            severity="warning", message="不该通配触发",
            dedupe_key="health:w", now=NOW)
        self._sql(
            "UPDATE automation_rules SET condition_json='[]' "
            "WHERE rule_id=?", (rule.rule_id,))
        results = engine.tick(now=NOW)
        self.assertEqual(results[0]["status"], "rejected_invalid")
        self.assertEqual(calls, [])
        alerts = AlertStore(self.db).list_alerts()
        self.assertTrue(any(
            a["category"] == "automation_corrupt" for a in alerts))
        # params 非 dict 同样拒绝，不默认执行。
        self._sql(
            "UPDATE automation_rules SET condition_json='{}', "
            "params_json='\"x\"' WHERE rule_id=?", (rule.rule_id,))
        results = engine.tick(now=NOW + timedelta(hours=2))
        self.assertEqual(results[0]["status"], "rejected_invalid")
        self.assertEqual(calls, [])

    def test_corrupt_chain_depth_rejected_and_not_repeated(self):
        for depth in ("bad", -1, 99):
            with self.subTest(depth=depth):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    data = root / "data"
                    data.mkdir()
                    db = data / "agent_state.sqlite3"
                    engine = RuleEngine(db, root=root, data_dir=data)
                    engine.add_rule(
                        "下游", "rule_executed", "notify_alert",
                        condition={"source_rule": "rule-upstream"},
                        params={"message": "x"},
                        cooldown_seconds=60, now=NOW)
                    with closing(sqlite3.connect(db)) as conn:
                        conn.execute(
                            "INSERT INTO rule_executions "
                            "(execution_id, rule_id, at, event_type, "
                            "event_key, action_type, status, detail, "
                            "chain_id, chain_depth) VALUES "
                            "('exec-up','rule-upstream',?,"
                            "'queue_idle','k','notify_alert',"
                            "'executed','', 'exec-up', ?)",
                            (NOW.isoformat(), depth))
                        conn.commit()
                    results = engine.tick(now=NOW)
                    self.assertEqual(
                        results[0]["status"], "rejected_invalid")
                    # 终局推进水位：再 tick 不重报。
                    self.assertEqual(
                        engine.tick(now=NOW + timedelta(hours=2)),
                        [])

    def test_garbage_last_triggered_rejected_with_alert(self):
        rule = self._notify("时间损坏", "queue_idle")
        self._sql(
            "UPDATE automation_rules SET last_triggered_at='垃圾' "
            "WHERE rule_id=?", (rule.rule_id,))
        results = self.engine.tick(now=NOW)
        self.assertEqual(results[0]["status"], "rejected_invalid")
        alerts = AlertStore(self.db).list_alerts()
        self.assertTrue(any(
            a["category"] == "automation_corrupt" for a in alerts))

    def test_ro_query_missing_table_vs_corrupt_schema(self):
        self.assertEqual(
            self.engine._ro_query("SELECT * FROM no_such_table_xyz"),
            [])
        with self.assertRaises(ar._DetectQueryError):
            self.engine._ro_query(
                "SELECT bad_column FROM automation_rules")
        # 事件表结构损坏 -> detect_failed，不降级为空执行。
        self._sql("CREATE TABLE platform_alerts (x TEXT)")
        self._notify("告警规则", "alert_raised")
        results = self.engine.tick(now=NOW)
        self.assertEqual(results[0]["status"], "detect_failed")

    def test_today_count_and_chain_visited_failure_fail_closed(self):
        self._notify("日计数", "schedule", {"daily_at": "03:00"})
        with mock.patch.object(
                self.engine, "_today_count",
                side_effect=sqlite3.Error("boom")):
            results = self.engine.tick(now=NOW)
        self.assertEqual(results[0]["status"], "detect_failed")
        self.assertEqual(
            [r for r in self.engine.executions()
             if r["status"] == "executed"], [])

    # ------------------------------------------------------ 名称碰撞
    def test_name_collision_and_source_rule_pinned(self):
        upstream = self._notify("上游", "queue_idle")
        with self.assertRaises(RuleError):
            self._notify(upstream.rule_id, "queue_idle")
        with self.assertRaises(RuleError):
            self._notify("rule-abcdef123456", "queue_idle")
        with self.assertRaises(RuleError):
            self._notify("rule-foo", "queue_idle")
        downstream = self._notify(
            "下游", "rule_executed", {"source_rule": "上游"})
        self.assertEqual(
            downstream.condition["source_rule"], upstream.rule_id)
        # 存量碰撞：他人名等于上游 id 时 get_rule id 优先。
        self._sql(
            "INSERT INTO automation_rules (rule_id, name, "
            "event_type, condition_json, action_type, params_json, "
            "enabled, cooldown_seconds, daily_limit, created_at, "
            "updated_at, trigger_count, enabled_since) VALUES "
            "('rule-impostor', ?, 'queue_idle', '{}', "
            "'notify_alert', '{\"message\": \"x\"}', 0, 60, 10, "
            "?, ?, 0, NULL)",
            (upstream.rule_id, NOW.isoformat(), NOW.isoformat()))
        self.assertEqual(
            self.engine.get_rule(upstream.rule_id).name, "上游")

    # ------------------------------------------------------ 事件消费
    def test_alert_events_consumed_in_order_not_latest_only(self):
        self._notify("告警消费", "alert_raised")
        store = AlertStore(self.db)
        for index in range(3):
            store.raise_alert(
                source="health", category="health_check",
                severity="warning", message=f"事件{index}",
                dedupe_key=f"health:{index}",
                now=NOW + timedelta(minutes=index))
        details = []
        for offset in (3, 5, 7):
            results = self.engine.tick(
                now=NOW + timedelta(minutes=offset))
            self.assertEqual(results[0]["status"], "executed")
            details.append(results[0]["detail"])
        self.assertIn("事件0", details[0])
        self.assertIn("事件1", details[1])
        self.assertIn("事件2", details[2])

    def test_alert_filter_beyond_first_50_rows(self):
        self._notify("严重告警", "alert_raised",
                     {"severity": "critical"})
        store = AlertStore(self.db)
        for index in range(55):
            store.raise_alert(
                source="health", category="health_check",
                severity="warning", message=f"普通{index}",
                dedupe_key=f"health:w{index}", now=NOW)
        store.raise_alert(
            source="health", category="health_check",
            severity="critical", message="严重事件",
            dedupe_key="health:crit", now=NOW)
        results = self.engine.tick(now=NOW)
        self.assertEqual(results[0]["status"], "executed")
        self.assertIn("严重事件", results[0]["detail"])

    def test_terminal_chain_depth_skip_not_repeated(self):
        self._notify("深下游", "rule_executed",
                     {"source_rule": "rule-upstream"})
        self._insert_execution(
            "exec-deep", "rule-upstream", NOW,
            chain_depth=ar.MAX_CHAIN_DEPTH)
        first = self.engine.tick(now=NOW)
        self.assertEqual(first[0]["status"], "skipped_chain_depth")
        self.assertEqual(
            self.engine.tick(now=NOW + timedelta(hours=2)), [])
        skipped = [r for r in self.engine.executions(limit=50)
                   if r["status"] == "skipped_chain_depth"]
        self.assertEqual(len(skipped), 1)

    # ------------------------------------------------------ DoS/日计数
    def test_today_count_sql_window_and_garbage_counts(self):
        rule = self._notify("日限", "schedule",
                            {"daily_at": "03:00"}, daily_limit=1)
        for index in range(50):
            self._insert_execution(
                f"exec-old{index}", rule.rule_id,
                NOW - timedelta(days=30), event_key=f"old{index}")
        self.assertEqual(self.engine._today_count(rule.rule_id, NOW),
                         0)
        self._insert_execution(
            "exec-garbage", rule.rule_id, NOW, event_key="g")
        self._sql(
            "UPDATE rule_executions SET at='garbage' "
            "WHERE execution_id='exec-garbage'")
        self.assertEqual(self.engine._today_count(rule.rule_id, NOW),
                         1)
        results = self.engine.tick(now=NOW)
        self.assertEqual(results[0]["status"], "skipped_daily_limit")

    # ------------------------------------------------------ L 终端注入
    def test_control_chars_rejected_and_format_strips_ansi(self):
        with self.assertRaises(RuleError):
            self._notify("坏\x1b[31m名", "queue_idle")
        with self.assertRaises(RuleError):
            validate_action("notify_alert",
                            {"message": "hi\x07there"})
        with self.assertRaises(RuleError):
            validate_action("enqueue_task",
                            {"payload": "查看项目结构\x1b[2J"})
        with self.assertRaises(RuleError):
            validate_action("enqueue_task", {
                "payload": "查看项目结构", "title": "t\nx"})
        text = format_rules({
            "total": 1, "enabled_count": 1,
            "rules": [{
                "name": "evil\x1b[31mred\x07", "rule_id": "rule-x",
                "enabled": True, "event_type": "queue_idle",
                "condition": {}, "action_type": "notify_alert",
                "params": {"message": "\x1b[2Jhi"},
                "cooldown_seconds": 60, "daily_limit": 1,
                "trigger_count": 0}],
            "executions": [{
                "at": NOW.isoformat(), "status": "executed",
                "detail": "\x1b[31mboom\x00"}]})
        self.assertNotIn("\x1b", text)
        self.assertFalse(any(ord(c) < 32 and c != "\n"
                             for c in text))

    def test_skipped_tick_cap_recorded_and_deduped(self):
        for index in range(3):
            self._notify(f"上限{index}", "queue_idle")
        with mock.patch.object(ar, "MAX_TICK_EXECUTIONS", 1):
            first = self.engine.tick(now=NOW)
            second = self.engine.tick(now=NOW)
        self.assertEqual(
            len([r for r in first
                 if r["status"] == "skipped_tick_cap"]), 2)
        # 第二轮一格执行、另一格再撞上限：结果仍报，落库去重。
        self.assertEqual(
            len([r for r in second
                 if r["status"] == "skipped_tick_cap"]), 1)
        recorded = [r for r in self.engine.executions(limit=50)
                    if r["status"] == "skipped_tick_cap"]
        self.assertEqual(len(recorded), 2)

    def test_crud_audit_log(self):
        rule = self._notify("审计规则", "queue_idle", enabled=False)
        self.engine.set_enabled(rule.rule_id, True, now=NOW)
        self.engine.set_enabled(rule.rule_id, False, now=NOW)
        self.engine.remove_rule(rule.rule_id, now=NOW)
        actions = [row["action"]
                   for row in reversed(self.engine.audit_log())]
        self.assertEqual(actions, ["rule_added", "rule_enabled",
                                   "rule_disabled", "rule_removed"])

    # ------------------------------------------------------ C路 L3 报告
    def test_report_pending_approval_not_executed_no_chain(self):
        self.engine.add_rule(
            "空闲报告", "queue_idle", "generate_report",
            params={}, cooldown_seconds=60, daily_limit=1, now=NOW)
        self._notify("报告下游", "rule_executed",
                     {"source_rule": "空闲报告"})
        results = self.engine.tick(now=NOW)
        by_name = {r["name"]: r for r in results}
        self.assertEqual(by_name["空闲报告"]["status"],
                         "pending_approval")
        self.assertNotIn("报告下游", by_name)
        rows = self.engine.executions(limit=50)
        self.assertEqual(
            [r["status"] for r in rows], ["pending_approval"])
        self.assertFalse(
            (self.data / "reports" / "platform_report.md").exists())


if __name__ == "__main__":
    unittest.main()
