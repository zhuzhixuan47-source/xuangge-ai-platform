"""技能库扩充+本地市场雏形测试：新技能、目录、安装校验、启用门。"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_chat import AgentChatService  # noqa: E402
from xg_platform.skills import (  # noqa: E402
    SkillError, collect_skill_rows, enabled_skills, install_local_skill,
    load_catalog, load_skill_state, load_skills, parse_skill,
    search_catalog, set_skill_enabled, skill_enabled,
)

NEW_SKILLS = {"log_troubleshooting", "config_audit",
              "data_quality_check", "weekly_report",
              "dependency_health_check"}


def _package(**overrides):
    data = {
        "name": "my_skill", "title": "我的技能",
        "description": "本地安装演示技能",
        "triggers": ["我的技能", "演示一下"],
        "capabilities": ["project.read", "task.review"],
        "parameters": {"path": ""},
        "steps": [{"title": "看目录",
                   "tool_id": "project.list_directory",
                   "arguments": {"path": "{path}"}}],
        "acceptance": ["产出齐全", "审计员复核 PASS"],
        "category": "自定义", "version": "0.1.0", "rating": 4.0,
    }
    data.update(overrides)
    return data


class NewBuiltinSkillTests(unittest.TestCase):
    def test_new_skills_metadata_and_catalog(self):
        skills = load_skills()
        self.assertTrue(NEW_SKILLS <= set(skills))
        for name in NEW_SKILLS:
            skill = skills[name]
            self.assertTrue(skill.category)
            self.assertRegex(skill.version, r"^\d+\.\d+\.\d+$")
            self.assertTrue(0 < skill.rating <= 5)
            self.assertTrue(skill.acceptance)
        entries = load_catalog()
        self.assertEqual({e.name for e in entries}, set(skills))
        self.assertTrue(all(e.builtin for e in entries))
        hits = search_catalog("巡检", entries)
        self.assertIn("project_inspection", [e.name for e in hits])
        self.assertEqual(
            {e.name for e in search_catalog("代码质量", entries)},
            {"code_review", "dependency_health_check"})
        self.assertEqual(search_catalog("不存在的东西", entries), ())

    def test_metadata_validation(self):
        for overrides in ({"version": "v1"}, {"rating": 9},
                          {"rating": True}, {"category": ""},
                          {"enabled": True}):
            with self.assertRaises(SkillError, msg=str(overrides)):
                parse_skill(_package(**overrides))

    def test_catalog_drift_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            skills_dir = Path(tmp) / "skills"
            shutil.copytree(ROOT / "skills", skills_dir)
            catalog = json.loads(
                (skills_dir / "catalog.json").read_text(encoding="utf-8"))
            catalog["skills"][0]["rating"] = 1.0
            (skills_dir / "catalog.json").write_text(
                json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(SkillError):
                load_catalog(skills_dir)
            # 漏登同样拒绝
            catalog = json.loads(
                (ROOT / "skills" / "catalog.json").read_text(
                    encoding="utf-8"))
            catalog["skills"] = catalog["skills"][:-1]
            (skills_dir / "catalog.json").write_text(
                json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(SkillError):
                load_catalog(skills_dir)

    def test_builtin_search_patterns_stay_well_below_result_cap(self):
        # 回归：weekly_report 曾用 *.md 递归搜 docs/，在含
        # docs/audit_inputs 的真实项目里命中超 search_files
        # 200 条上限而整步失败（Windows 实测）。内置技能默认
        # 参数下的 search 模式必须远离上限，留足增长余量。
        import fnmatch
        for skill in load_skills().values():
            for step in skill.steps:
                if step.tool_id != "project.search_files":
                    continue
                pattern = step.arguments["pattern"]
                raw_path = step.arguments["path"]
                if raw_path.startswith("{"):
                    raw_path = skill.parameters[
                        raw_path.strip("{}")]
                base = ROOT / raw_path if raw_path else ROOT
                if not base.is_dir():
                    continue
                hits = sum(
                    1 for p in base.rglob("*")
                    if p.is_file() and fnmatch.fnmatch(p.name, pattern))
                self.assertLess(
                    hits, 150,
                    f"{skill.name}: pattern {pattern!r} in "
                    f"{raw_path!r} hits {hits}, too close to cap")

    def test_new_skills_execute_via_chat(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 五个新技能均含内容读取步骤（elevated），默认禁用，
            # 显式启用后才可经对话执行（v0.5 技能门）。
            data_dir = Path(tmp) / "data"
            for name in NEW_SKILLS:
                set_skill_enabled(name, True, data_dir=data_dir)
            service = AgentChatService(
                root=ROOT, data_dir=data_dir,
                registry_path=ROOT / "config" / "agents.json")
            for text, name in (
                    ("帮我做日志排查", "log_troubleshooting"),
                    ("配置审计一下", "config_audit"),
                    ("数据质量检查", "data_quality_check"),
                    ("生成周报", "weekly_report"),
                    ("依赖健康检查", "dependency_health_check")):
                reply = service.handle_text(text)
                self.assertEqual(reply.tool_id, f"skill:{name}", text)
                self.assertEqual(reply.status, "completed",
                                 f"{text}: {reply.summary}")
                self.assertEqual(reply.verdict, "PASS", text)


class InstallAndEnableGateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.skills_dir = base / "skills"
        shutil.copytree(ROOT / "skills", self.skills_dir)
        self.data_dir = base / "data"
        self.package = base / "my_skill.json"

    def tearDown(self):
        self._tmp.cleanup()

    def _write_package(self, **overrides):
        self.package.write_text(
            json.dumps(_package(**overrides), ensure_ascii=False),
            encoding="utf-8")
        return self.package

    def test_install_default_disabled_then_enable(self):
        skill = install_local_skill(
            self._write_package(), skills_dir=self.skills_dir,
            data_dir=self.data_dir)
        self.assertEqual(skill.name, "my_skill")
        state = load_skill_state(self.data_dir)
        self.assertIn("my_skill", state["installed"])
        self.assertFalse(skill_enabled("my_skill", state))
        self.assertNotIn("my_skill", enabled_skills(
            self.skills_dir, data_dir=self.data_dir))
        # 内置技能不受影响，仍默认启用
        self.assertIn("project_inspection", enabled_skills(
            self.skills_dir, data_dir=self.data_dir))
        # 目录已维护：新技能登记且非内置
        entries = {e.name: e for e in load_catalog(self.skills_dir)}
        self.assertFalse(entries["my_skill"].builtin)
        self.assertEqual(entries["my_skill"].category, "自定义")
        # 显式启用后可用，禁用后不可用
        set_skill_enabled("my_skill", True,
                          skills_dir=self.skills_dir,
                          data_dir=self.data_dir)
        self.assertIn("my_skill", enabled_skills(
            self.skills_dir, data_dir=self.data_dir))
        set_skill_enabled("my_skill", False,
                          skills_dir=self.skills_dir,
                          data_dir=self.data_dir)
        self.assertNotIn("my_skill", enabled_skills(
            self.skills_dir, data_dir=self.data_dir))
        rows = collect_skill_rows(self.skills_dir,
                                  data_dir=self.data_dir)
        row = [r for r in rows["skills"] if r["name"] == "my_skill"][0]
        self.assertFalse(row["enabled"])
        self.assertFalse(row["builtin"])

    def test_install_rejects_overprivileged_and_duplicate(self):
        for overrides in (
                {"capabilities": ["project.read", "project.write"]},
                {"capabilities": ["project.read", "paper.trade"]},
                {"steps": [{"title": "写",
                            "tool_id": "project.write_text",
                            "arguments": {"path": "x",
                                          "content": "y"}}]},
                {"name": "project_inspection"}):
            with self.assertRaises(SkillError, msg=str(overrides)):
                install_local_skill(
                    self._write_package(**overrides),
                    skills_dir=self.skills_dir, data_dir=self.data_dir)
            self.assertFalse(
                (self.skills_dir / "my_skill.json").exists())
        install_local_skill(self._write_package(),
                            skills_dir=self.skills_dir,
                            data_dir=self.data_dir)
        with self.assertRaises(SkillError):  # 同名重复安装拒绝覆盖
            install_local_skill(self._write_package(),
                                skills_dir=self.skills_dir,
                                data_dir=self.data_dir)

    def test_corrupt_state_fail_closed(self):
        self.data_dir.mkdir(parents=True)
        (self.data_dir / "skill_state.json").write_text(
            "{broken", encoding="utf-8")
        with self.assertRaises(SkillError):
            load_skill_state(self.data_dir)
        rows = collect_skill_rows(self.skills_dir,
                                  data_dir=self.data_dir)
        self.assertEqual(rows["skills"], [])
        self.assertTrue(rows["error"])

    def test_chat_disabled_skill_blocked_with_hint(self):
        install_local_skill(self._write_package(),
                            skills_dir=self.skills_dir,
                            data_dir=self.data_dir)
        # 对话服务读 root/skills；用临时 root 拼最小结构不可行，
        # 改为直接验证服务在真实 root 下禁用内置技能的拦截：
        set_skill_enabled("weekly_report", False,
                          skills_dir=ROOT / "skills",
                          data_dir=self.data_dir)
        service = AgentChatService(
            root=ROOT, data_dir=self.data_dir,
            registry_path=ROOT / "config" / "agents.json")
        reply = service.handle_text("生成周报")
        self.assertEqual(reply.status, "blocked_not_enabled")
        self.assertIn("enable weekly_report", reply.summary)
        self.assertIn("未启用", service.handle_command("/skills"))
        # 重新启用后恢复执行
        set_skill_enabled("weekly_report", True,
                          skills_dir=ROOT / "skills",
                          data_dir=self.data_dir)
        service = AgentChatService(
            root=ROOT, data_dir=self.data_dir,
            registry_path=ROOT / "config" / "agents.json")
        reply = service.handle_text("生成周报")
        self.assertEqual(reply.status, "completed")

    def test_cli_catalog_search_install_enable(self):
        def run_cli(*argv):
            return subprocess.run(
                [sys.executable, str(ROOT / "tools" / "skills.py"),
                 "--skills-dir", str(self.skills_dir),
                 "--data-dir", str(self.data_dir), *argv],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120)

        proc = run_cli("catalog")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("技能目录 8 个", proc.stdout)
        self.assertIn("评分", proc.stdout)
        proc = run_cli("search", "周报")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("weekly_report", proc.stdout)
        proc = run_cli("install-local", str(self._write_package()))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("默认禁用", proc.stdout)
        proc = run_cli("run", "my_skill")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("未启用", proc.stdout)
        proc = run_cli("enable", "my_skill")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("已启用", proc.stdout)
        proc = run_cli("list")
        self.assertIn("my_skill", proc.stdout)
        proc = run_cli("install-local", str(self._write_package(
            capabilities=["project.read", "okx.trade"])))
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
