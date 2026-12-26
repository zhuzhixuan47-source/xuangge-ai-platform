"""安全审计 R4 路线 B 回归：技能门/目标预算/量化 DoS 与间隙。

覆盖 H1-H3、M1-M10 与低危顺手项。全离线、零成本，
不启动 Listener/SCM，不联网。symlink 用例 Windows skip。
"""
from __future__ import annotations

import importlib.util
import io
import json
import math
import os
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform import agent_goals  # noqa: E402
from xg_platform.agent_chat import AgentChatService  # noqa: E402
from xg_platform.agent_goals import (  # noqa: E402
    GoalError, GoalRunner, GoalStore, StepResult,
    default_lifetime_budget)
from xg_platform.paper_trading import Candle  # noqa: E402
from xg_platform.quant_research import (  # noqa: E402
    QuantResearchError, resample_candles, risk_budget_report,
    rolling_sharpe, run_strategy_combo_backtest)
from xg_platform.skills import (  # noqa: E402
    SkillError, SkillRunner, enabled_skills, install_local_skill,
    load_catalog, load_skill_state, load_skills, parse_skill,
    set_skill_enabled, skill_enabled)

WINDOWS = os.name == "nt"


def _package(**overrides):
    data = {
        "name": "my_skill", "title": "我的技能",
        "description": "本地安装演示技能",
        "triggers": ["我的技能"],
        "capabilities": ["project.read"],
        "parameters": {"path": ""},
        "steps": [{"title": "看目录",
                   "tool_id": "project.list_directory",
                   "arguments": {"path": "{path}"}}],
        "acceptance": ["产出齐全"],
        "category": "自定义", "version": "0.1.0", "rating": 4.0,
    }
    data.update(overrides)
    return data


def _series(closes, start=0):
    return [Candle(start + i, c, c * 1.001, c * 0.999, c)
            for i, c in enumerate(closes)]


class SkillStateSecurityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.skills_dir = base / "skills"
        shutil.copytree(ROOT / "skills", self.skills_dir)
        self.data_dir = base / "data"
        self.package = base / "pkg.json"

    def _write_package(self, **overrides):
        self.package.write_text(
            json.dumps(_package(**overrides), ensure_ascii=False),
            encoding="utf-8")
        return self.package

    @unittest.skipIf(WINDOWS, "symlink creation needs privilege")
    def test_h1_preplanted_tmp_symlink_not_followed(self):
        self.data_dir.mkdir(parents=True)
        victim = Path(self._tmp.name) / "victim.txt"
        victim.write_text("ORIGINAL", encoding="utf-8")
        # 旧版可预测 tmp 名预置 symlink 指向 victim。
        planted = self.data_dir / \
            f".skill_state.json.{os.getpid()}.tmp"
        planted.symlink_to(victim)
        set_skill_enabled("weekly_report", True,
                          skills_dir=self.skills_dir,
                          data_dir=self.data_dir)
        self.assertEqual(victim.read_text(encoding="utf-8"),
                         "ORIGINAL")
        state = load_skill_state(self.data_dir)
        self.assertIn("weekly_report", state["enabled"])
        # catalog tmp 同理。
        catalog_victim = Path(self._tmp.name) / "victim2.txt"
        catalog_victim.write_text("ORIGINAL2", encoding="utf-8")
        (self.skills_dir / f".catalog.json.{os.getpid()}.tmp") \
            .symlink_to(catalog_victim)
        install_local_skill(self._write_package(),
                            skills_dir=self.skills_dir,
                            data_dir=self.data_dir)
        self.assertEqual(catalog_victim.read_text(encoding="utf-8"),
                         "ORIGINAL2")
        self.assertIn("my_skill",
                      {e.name for e in load_catalog(self.skills_dir)})

    def test_m6_enable_bound_to_content_hash(self):
        install_local_skill(self._write_package(),
                            skills_dir=self.skills_dir,
                            data_dir=self.data_dir)
        set_skill_enabled("my_skill", True,
                          skills_dir=self.skills_dir,
                          data_dir=self.data_dir)
        self.assertIn("my_skill", enabled_skills(
            self.skills_dir, data_dir=self.data_dir))
        # 内容变化自动失效，须重新 enable。
        path = self.skills_dir / "my_skill.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["description"] = "被篡改的描述"
        path.write_text(json.dumps(data, ensure_ascii=False),
                        encoding="utf-8")
        self.assertNotIn("my_skill", enabled_skills(
            self.skills_dir, data_dir=self.data_dir))
        set_skill_enabled("my_skill", True,
                          skills_dir=self.skills_dir,
                          data_dir=self.data_dir)
        self.assertIn("my_skill", enabled_skills(
            self.skills_dir, data_dir=self.data_dir))

    def test_m6_legacy_list_state_migration(self):
        # 旧 list 形式：不误杀已启用；下一次保存绑定哈希，
        # 此后内容变化失效。
        self.data_dir.mkdir(parents=True)
        (self.data_dir / "skill_state.json").write_text(json.dumps({
            "installed": [], "enabled": ["weekly_report"],
            "disabled": []}), encoding="utf-8")
        self.assertIn("weekly_report", enabled_skills(
            self.skills_dir, data_dir=self.data_dir))
        set_skill_enabled("project_inspection", False,
                          skills_dir=self.skills_dir,
                          data_dir=self.data_dir)
        saved = json.loads(
            (self.data_dir / "skill_state.json").read_text(
                encoding="utf-8"))
        self.assertIsInstance(saved["enabled"], dict)
        self.assertRegex(saved["enabled"]["weekly_report"],
                         r"^[0-9a-f]{64}$")
        path = self.skills_dir / "weekly_report.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["description"] = "改动后应失效"
        path.write_text(json.dumps(data, ensure_ascii=False),
                        encoding="utf-8")
        self.assertNotIn("weekly_report", enabled_skills(
            self.skills_dir, data_dir=self.data_dir))

    def test_m6_stale_enabled_cleaned_on_save(self):
        self.data_dir.mkdir(parents=True)
        (self.data_dir / "skill_state.json").write_text(json.dumps({
            "installed": ["ghost_skill"],
            "enabled": {"ghost_skill": "0" * 64},
            "disabled": ["ghost_skill"]}), encoding="utf-8")
        set_skill_enabled("weekly_report", True,
                          skills_dir=self.skills_dir,
                          data_dir=self.data_dir)
        saved = json.loads(
            (self.data_dir / "skill_state.json").read_text(
                encoding="utf-8"))
        self.assertNotIn("ghost_skill", saved["enabled"])
        self.assertNotIn("ghost_skill", saved["installed"])
        self.assertNotIn("ghost_skill", saved["disabled"])

    def test_m7_concurrent_state_updates_not_lost(self):
        names = ["weekly_report", "code_review", "config_audit",
                 "document_summary", "log_troubleshooting",
                 "data_quality_check", "dependency_health_check",
                 "project_inspection"]

        def toggle(name):
            set_skill_enabled(name, True,
                              skills_dir=self.skills_dir,
                              data_dir=self.data_dir)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(toggle, names))
        state = load_skill_state(self.data_dir)
        self.assertTrue(set(names) <= set(state["enabled"]))

    def test_low_reserved_name_and_catalog_cross_checks(self):
        with self.assertRaises(SkillError):
            install_local_skill(self._write_package(name="catalog"),
                                skills_dir=self.skills_dir,
                                data_dir=self.data_dir)
        self.assertTrue((self.skills_dir / "catalog.json").exists())
        # description/triggers 漂移拒绝。
        catalog = json.loads(
            (self.skills_dir / "catalog.json").read_text(
                encoding="utf-8"))
        catalog["skills"][0]["description"] = "谎报描述"
        (self.skills_dir / "catalog.json").write_text(
            json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(SkillError):
            load_catalog(self.skills_dir)
        # builtin 与 installed 状态漂移拒绝（传 data_dir 时）。
        shutil.copytree(ROOT / "skills", self.skills_dir,
                        dirs_exist_ok=True)
        install_local_skill(self._write_package(),
                            skills_dir=self.skills_dir,
                            data_dir=self.data_dir)
        catalog = json.loads(
            (self.skills_dir / "catalog.json").read_text(
                encoding="utf-8"))
        for entry in catalog["skills"]:
            if entry["name"] == "my_skill":
                entry["builtin"] = True
        (self.skills_dir / "catalog.json").write_text(
            json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(SkillError):
            load_catalog(self.skills_dir, data_dir=self.data_dir)

    def test_low_install_rollback_restores_state_and_catalog(self):
        before_catalog = (self.skills_dir / "catalog.json") \
            .read_bytes()
        from xg_platform import skills as skills_module
        with mock.patch.object(
                skills_module, "_write_catalog_unlocked",
                side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                install_local_skill(self._write_package(),
                                    skills_dir=self.skills_dir,
                                    data_dir=self.data_dir)
        self.assertFalse((self.skills_dir / "my_skill.json").exists())
        self.assertEqual(
            (self.skills_dir / "catalog.json").read_bytes(),
            before_catalog)
        state = load_skill_state(self.data_dir)
        self.assertNotIn("my_skill", state["installed"])

    def test_low_skill_enabled_without_skill_is_false(self):
        state = {"installed": frozenset(), "enabled": frozenset(),
                 "disabled": frozenset(), "enabled_hashes": {}}
        self.assertFalse(skill_enabled("project_inspection", state))
        self.assertFalse(
            skill_enabled("project_inspection", state, None))

    def test_low_bidi_and_acceptance_length_rejected(self):
        with self.assertRaises(SkillError):
            parse_skill(_package(title="标题‮evil"))
        with self.assertRaises(SkillError):
            parse_skill(_package(acceptance=["x" * 201]))

    def test_m8_runner_enabled_check_fail_closed(self):
        skill = load_skills(self.skills_dir)["project_inspection"]
        runner = SkillRunner(
            composite=None, enabled_check=lambda _s: False)
        with self.assertRaises(SkillError):
            runner.run(skill, task_id="t", goal="巡检")
        runner = SkillRunner(
            composite=None,
            enabled_check=lambda _s: (_ for _ in ()).throw(
                RuntimeError("boom")))
        with self.assertRaises(SkillError):
            runner.run(skill, task_id="t", goal="巡检")


class ChatSkillRefreshTests(unittest.TestCase):
    def test_m8_snapshot_refresh_and_elevated_priority(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            service = AgentChatService(
                root=ROOT, data_dir=data_dir,
                registry_path=ROOT / "config" / "agents.json")
            # 长驻服务创建后禁用 standard 技能，执行前复验拦截。
            set_skill_enabled("project_inspection", False,
                              data_dir=data_dir)
            reply = service.handle_text("帮我做一次项目巡检报告")
            self.assertEqual(reply.status, "blocked_not_enabled")
            # 重新启用后恢复（快照刷新双向有效）。
            set_skill_enabled("project_inspection", True,
                              data_dir=data_dir)
            reply = service.handle_text("帮我做一次项目巡检报告")
            self.assertEqual(reply.status, "completed")
            self.assertEqual(reply.skill_steps, 3)
            # 被禁 elevated 命中数不低于已启用 standard 时
            # 优先拦截，不借 standard 绕过。
            reply = service.handle_text("项目巡检 代码审查")
            self.assertEqual(reply.status, "blocked_not_enabled")
            self.assertEqual(reply.tool_id, "skill:code_review")


class GoalBudgetSecurityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "data" / "agent_state.sqlite3"
        self.store = GoalStore(self.db)

    def _goal(self, **kwargs):
        defaults = dict(
            title="预算目标", description="查看项目结构；查看系统信息",
            acceptance=["标记"], max_steps=10, max_cost_usd="0.10")
        defaults.update(kwargs)
        return self.store.create(**defaults)

    def test_h3_migration_only_backfills_null_columns(self):
        legacy = Path(self._tmp.name) / "legacy.sqlite3"
        with closing(sqlite3.connect(legacy)) as db:
            db.executescript("""
                CREATE TABLE agent_goals (
                    goal_id TEXT PRIMARY KEY, title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    acceptance_json TEXT NOT NULL,
                    max_steps INTEGER NOT NULL,
                    max_cost_usd TEXT NOT NULL,
                    lifetime_max_steps INTEGER,
                    lifetime_max_cost_usd TEXT,
                    status TEXT NOT NULL, steps_used INTEGER NOT NULL,
                    cost_used_usd TEXT NOT NULL, verdict TEXT,
                    summary TEXT NOT NULL, created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL);
                INSERT INTO agent_goals VALUES
                    ('g-low-steps','a','查看','["x"]',10,'0.10',2,NULL,
                     'pending',0,'0',NULL,'','2026-01-01','2026-01-01'),
                    ('g-low-cost','b','查看','["x"]',10,'0.10',NULL,'0.25',
                     'pending',0,'0',NULL,'','2026-01-01','2026-01-01'),
                    ('g-illegal','c','查看','["x"]',9999,'nan',-5,
                     'Infinity','bogus',-3,'nan',NULL,'',
                     '2026-01-01','2026-01-01'),
                    ('g-huge','d','查看','["x"]',10,'0.10',99999,'999',
                     'pending',0,'0',NULL,'','2026-01-01','2026-01-01');
            """)
            db.commit()
        store = GoalStore(legacy)  # 非法行不打崩全库
        low_steps = store.get("g-low-steps")
        self.assertEqual(low_steps.lifetime_max_steps, 2)
        self.assertEqual(low_steps.lifetime_max_cost_usd, "1.00")
        low_cost = store.get("g-low-cost")
        self.assertEqual(low_cost.lifetime_max_cost_usd, "0.25")
        self.assertEqual(low_cost.lifetime_max_steps, 100)
        illegal = store.get("g-illegal")
        self.assertEqual(illegal.max_steps, 50)
        self.assertEqual(illegal.lifetime_max_steps, 1)
        self.assertEqual(illegal.status, "failed")
        huge = store.get("g-huge")
        self.assertEqual(huge.lifetime_max_steps, 500)
        self.assertEqual(huge.lifetime_max_cost_usd, "50")
        for args in ((0, "0.10"), (51, "0.10"), (10, "nan"),
                     (10, "-1"), (True, "0.10")):
            with self.assertRaises(GoalError, msg=str(args)):
                default_lifetime_budget(*args)

    def test_m1_single_step_cost_capped_and_invalid_full_charge(self):
        for bad_cost in ("garbage", "NaN", "Infinity", "-5", "100"):
            store = GoalStore(
                Path(self._tmp.name) / f"db-{bad_cost}.sqlite3")
            goal = store.create(
                title=f"t-{bad_cost}", description="查看项目结构",
                acceptance=["标记"], max_steps=10,
                max_cost_usd="0.10")
            result = GoalRunner(
                store, lambda *_a: StepResult(
                    status="completed", output="标记",
                    audit_id="a", cost_usd=bad_cost)).run(goal.goal_id)
            self.assertEqual(result.status, "budget_exceeded",
                             bad_cost)
            # 记账封顶为剩余额度，不超记。
            self.assertEqual(result.cost_used_usd, "0.10", bad_cost)
            self.assertEqual(
                store.cumulative_cost_usd(goal.goal_id), "0.10")
            self.assertEqual(store.get(goal.goal_id).status,
                             "budget_exceeded")

    def test_m2_intent_record_and_self_check_exception_counts(self):
        goal = self._goal(description="查看项目结构")

        class ExplodingChecker:
            def evaluate(self, **_kwargs):
                raise RuntimeError("checker boom")

        result = GoalRunner(
            self.store,
            lambda *_a: StepResult(status="completed", output="标记",
                                   audit_id="a"),
            self_checker=ExplodingChecker()).run(goal.goal_id)
        self.assertEqual(result.status, "failed")
        steps = self.store.steps(goal.goal_id)
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["decision"], "fail:self_check_error")
        self.assertEqual(self.store.cumulative_steps(goal.goal_id), 1)
        self.assertNotEqual(self.store.get(goal.goal_id).status,
                            "running")
        # intent 行崩溃遗留：recover 标记 interrupted 且计数。
        goal2 = self._goal(title="中断目标", description="查看结构")
        self.store.claim_run(goal2.goal_id, run_lease="lease-1")
        self.store.begin_step(goal_id=goal2.goal_id, step_index=0,
                              attempt=1, task="查看结构")
        stale = (datetime.now(timezone.utc)
                 - timedelta(hours=2)).isoformat()
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("UPDATE agent_goals SET updated_at=? "
                       "WHERE goal_id=?", (stale, goal2.goal_id))
            db.commit()
        recovered = self.store.recover_interrupted(
            stale_after_seconds=3600)
        self.assertEqual([r["goal_id"] for r in recovered],
                         [goal2.goal_id])
        self.assertEqual(self.store.steps(goal2.goal_id)[0]["status"],
                         "interrupted")
        self.assertEqual(self.store.cumulative_steps(goal2.goal_id), 1)
        # 租约失效后活 runner 更新被拒，不覆盖回收状态。
        with self.assertRaises(GoalError):
            self.store.update(goal2.goal_id, status="completed",
                              run_lease="lease-1")

    def test_m3_row_validation_and_update_state_machine(self):
        goal = self._goal()
        with closing(sqlite3.connect(self.db)) as db:
            db.execute(
                "UPDATE agent_goals SET status='bogus', steps_used=-3,"
                " cost_used_usd='nan', lifetime_max_steps=99999,"
                " max_cost_usd='999' WHERE goal_id=?",
                (goal.goal_id,))
            db.execute(
                "INSERT INTO goal_steps(goal_id,step_index,attempt,"
                "task,status,decision,summary,output_preview,audit_id,"
                "cost_usd,created_at,units) VALUES "
                "(?,0,1,'x','completed','continue','','',NULL,"
                "'garbage','2026-01-01',1)", (goal.goal_id,))
            db.commit()
        loaded = self.store.get(goal.goal_id)
        self.assertEqual(loaded.status, "failed")
        self.assertEqual(loaded.steps_used, 0)
        self.assertEqual(loaded.lifetime_max_steps, 500)
        self.assertEqual(loaded.max_cost_usd, "5")
        # 非法成本行按终身上限全额累计，不跳过。
        self.assertEqual(
            self.store.cumulative_cost_usd(goal.goal_id),
            loaded.lifetime_max_cost_usd)
        goal2 = self._goal(title="状态机", description="查看结构")
        self.store.update(goal2.goal_id, status="completed")
        with self.assertRaises(GoalError):  # completed 不可复活
            self.store.update(goal2.goal_id, status="pending")
        with self.assertRaises(GoalError):
            self.store.update(goal2.goal_id, max_steps=5)
        goal3 = self._goal(title="计数", description="查看结构")
        for kwargs in ({"status": "bogus"}, {"steps_used": -1},
                       {"steps_used": True},
                       {"cost_used_usd": "nan"},
                       {"cost_used_usd": "-1"}):
            with self.assertRaises(GoalError, msg=str(kwargs)):
                self.store.update(goal3.goal_id, **kwargs)

    def test_m4_clone_shares_lifetime_budget(self):
        goal = self._goal(lifetime_max_steps=2)
        clone = self._goal(lifetime_max_steps=500)  # 预置克隆
        runner = GoalRunner(
            self.store,
            lambda *_a: StepResult(status="completed", output="普通",
                                   audit_id="a"))
        first = runner.run(goal.goal_id)
        self.assertEqual(first.status, "acceptance_failed")
        # 克隆共享家族额度（上限取最小 2），拒绝再跑。
        second = runner.run(clone.goal_id)
        self.assertEqual(second.status, "budget_exceeded")
        self.assertIn("fail:lifetime_budget_exhausted",
                      second.decisions)
        # 耗尽后新建克隆拒绝并指向既有目标。
        with self.assertRaises(GoalError) as ctx:
            self._goal()
        self.assertIn(goal.goal_id, str(ctx.exception))
        # 全局目标数上限。
        with mock.patch.object(agent_goals, "MAX_TOTAL_GOALS", 2):
            with self.assertRaises(GoalError):
                self._goal(title="另一个", description="别的目标")

    def test_m5_skill_units_metered(self):
        goal = self._goal(description="查看项目结构", max_steps=2)
        result = GoalRunner(
            self.store,
            lambda *_a: StepResult(status="completed", output="标记",
                                   audit_id="a",
                                   step_units=3)).run(goal.goal_id)
        self.assertEqual(result.status, "budget_exceeded")
        self.assertEqual(result.steps_used, 3)
        self.assertEqual(self.store.cumulative_steps(goal.goal_id), 3)
        self.assertEqual(self.store.steps(goal.goal_id)[0]["units"], 3)

    def test_low_goal_text_and_query_limits(self):
        with self.assertRaises(GoalError):
            self._goal(title="标题‮evil")
        with self.assertRaises(GoalError):
            self._goal(acceptance=["x" * 201])
        goal = self._goal()
        for index in range(7):
            self.store.record_step(
                goal_id=goal.goal_id, step_index=index, attempt=1,
                task="x", status="completed", decision="continue",
                summary="", output="", audit_id=None,
                cost_usd="0.0005")
        self.assertEqual(len(self.store.steps(goal.goal_id, limit=5)),
                         5)
        self.assertLessEqual(
            len(self.store.audit_events(goal.goal_id, limit=3)), 3)


class QuantSecurityTests(unittest.TestCase):
    def _run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "quant_research.py"),
             *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120)

    def test_h2_cli_caps_before_generation_and_load(self):
        proc = self._run_cli("combo", "--sample",
                             "--candles", "999999")
        self.assertEqual(proc.returncode, 2)
        proc = self._run_cli(
            "portfolio", "--files",
            ",".join(f"f{i}.json" for i in range(17)))
        self.assertEqual(proc.returncode, 2)
        with tempfile.TemporaryDirectory() as tmp:
            big = Path(tmp) / "big.json"
            big.write_bytes(b" " * (8 * 1024 * 1024 + 1))
            proc = self._run_cli("portfolio", "--files", str(big))
            self.assertEqual(proc.returncode, 2)
        # --equities 上限 20000 个值，最短构造也超 Windows 命令行
        # 上限（32767 字符，WinError 206），子进程传参过不去；
        # 改进程内直调同一 CLI main()，上限与退出码断言不变。
        spec = importlib.util.spec_from_file_location(
            "quant_research_cli",
            ROOT / "tools" / "quant_research.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        self.assertEqual(cli.MAX_CLI_EQUITIES, 20000)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = cli.main(["decay", "--equities",
                             ",".join(["100"] * 20001)])
        self.assertEqual(code, 2)
        self.assertIn("--equities must contain 1..20000",
                      stderr.getvalue())

    def test_h2_rolling_sharpe_matches_naive(self):
        equities = [100.0]
        for i in range(300):
            equities.append(equities[-1] * math.exp(
                0.001 * math.sin(i / 7.0) + 0.0002))
        rolling = rolling_sharpe(equities, window=50)
        returns = [math.log(equities[i] / equities[i - 1])
                   for i in range(1, len(equities))]
        sample = returns[-50:]
        expected = round(statistics.fmean(sample)
                         / statistics.stdev(sample)
                         * math.sqrt(8760.0), 4)
        self.assertAlmostEqual(rolling[-1], expected, places=3)
        # 大窗口 O(n)：2 万根窗口 1000 直接完成。
        big = rolling_sharpe(
            [100.0 * (1.0001 ** i) for i in range(20000)],
            window=1000)
        self.assertEqual(len(big), 20000)

    def test_m9_sparse_bucket_and_gap_signal_expiry(self):
        base = 1_767_225_600_000  # 2026-01-01T00:00Z
        sparse = [Candle(base + offset, 100, 101, 99, 100)
                  for offset in (0, 1_800_000, 3_600_000, 7_200_000)]
        self.assertEqual(resample_candles(sparse, "1H", "4H"), [])
        # 趋势信号间隙后过期 + MR 窗口不连续不发信号。
        closes = [100.0 * (1.002 ** i) for i in range(100)]
        rows = _series(closes) + _series(
            [closes[-1]] * 40, start=200)
        result = run_strategy_combo_backtest(
            rows, trend_weight=0.6, mean_reversion_weight=0.4,
            trend_fast=2, trend_slow=4)
        gap_point = result["points"][100]
        self.assertEqual(gap_point["trend_exposure"], 0.0)
        self.assertEqual(gap_point["mean_reversion_exposure"], 0.0)

    def test_m10_extreme_inputs_rejected(self):
        good = _series([100.0] * 40)
        for bad_ts in (True, 1.5, "3"):
            rows = list(good)
            rows[3] = Candle(bad_ts, 100, 101, 99, 100)
            with self.assertRaises(QuantResearchError, msg=str(bad_ts)):
                run_strategy_combo_backtest(rows)
        for bad_price in (math.inf, math.nan, 1e300, -1.0):
            rows = list(good)
            rows[3] = Candle(3, bad_price, bad_price, bad_price,
                             bad_price)
            with self.assertRaises(QuantResearchError,
                                   msg=str(bad_price)):
                run_strategy_combo_backtest(rows)
        proc = self._run_cli(
            "sizing", "--target-vol", "nan", "--realized-vol", "0.6",
            "--win-rate", "0.45", "--avg-win", "2", "--avg-loss", "1")
        self.assertEqual(proc.returncode, 2)

    def test_low_risk_budget_rules(self):
        base = [{"name": "Trend", "weight": 0.6, "volatility": 0.5}]
        with self.assertRaises(QuantResearchError):  # 归一去重
            risk_budget_report(10_000.0, base + [
                {"name": " trend ", "weight": 0.1,
                 "volatility": 0.3}])
        with self.assertRaises(QuantResearchError):  # 未知字段
            risk_budget_report(10_000.0, [
                {"name": "a", "weight": 0.1, "volatility": 0.3,
                 "leverage": 3}])
        with self.assertRaises(QuantResearchError):  # 字符串数字
            risk_budget_report(10_000.0, [
                {"name": "a", "weight": "0.1", "volatility": 0.3}])
        with self.assertRaises(QuantResearchError):  # bidi 名称
            risk_budget_report(10_000.0, [
                {"name": "a‮b", "weight": 0.1, "volatility": 0.3}])
        with self.assertRaises(QuantResearchError):  # 杠杆默认拒
            risk_budget_report(10_000.0, base, max_gross=2.0)
        leveraged = risk_budget_report(
            10_000.0, base, max_gross=2.0, allow_leverage=True)
        self.assertTrue(leveraged["leveraged"])
        self.assertIn("leveraged_gross_exposure",
                      leveraged["warnings"])
        # 建议值向下舍入：0.33339 缩放后不向上进位。
        result = risk_budget_report(
            10_000.0,
            [{"name": "a", "weight": 0.33339, "volatility": 0.3}],
            max_single_weight=0.33339)
        self.assertLessEqual(
            result["sleeves"][0]["suggested_weight"], 0.3333)


if __name__ == "__main__":
    unittest.main()
