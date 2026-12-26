"""智能体技能系统测试：校验白名单、匹配、执行、CLI、仪表盘。"""
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_chat import AgentChatService  # noqa: E402
from xg_platform.skills import (  # noqa: E402
    SkillError, load_skills, match_skill, parse_skill,
    render_arguments, set_skill_enabled,
)


def _skill_data(**overrides):
    data = {
        "name": "demo_skill", "title": "演示技能",
        "description": "只读演示",
        "triggers": ["演示技能"],
        "capabilities": ["project.read"],
        "parameters": {"path": ""},
        "steps": [{"title": "看目录",
                   "tool_id": "project.list_directory",
                   "arguments": {"path": "{path}"}}],
        "acceptance": ["产出齐全"],
    }
    data.update(overrides)
    return data


class SkillValidationTests(unittest.TestCase):
    def test_builtin_skills_load(self):
        skills = load_skills()
        self.assertEqual(
            set(skills),
            {"project_inspection", "code_review", "document_summary",
             "log_troubleshooting", "config_audit",
             "data_quality_check", "weekly_report",
             "dependency_health_check"})
        for skill in skills.values():
            self.assertTrue(skill.acceptance)
            self.assertIn("project.read", skill.capabilities)

    def test_write_capability_denied(self):
        with self.assertRaises(SkillError):
            parse_skill(_skill_data(
                capabilities=["project.read", "project.write"]))

    def test_trading_capability_denied(self):
        with self.assertRaises(SkillError):
            parse_skill(_skill_data(
                capabilities=["project.read", "paper.trade"]))

    def test_write_tool_denied(self):
        with self.assertRaises(SkillError):
            parse_skill(_skill_data(steps=[{
                "title": "写", "tool_id": "project.write_text",
                "arguments": {"path": "x", "content": "y"}}]))

    def test_undeclared_placeholder_denied(self):
        with self.assertRaises(SkillError):
            parse_skill(_skill_data(steps=[{
                "title": "看", "tool_id": "project.list_directory",
                "arguments": {"path": "{nope}"}}]))

    def test_missing_acceptance_denied(self):
        with self.assertRaises(SkillError):
            parse_skill(_skill_data(acceptance=[]))

    def test_bad_file_rejected_not_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "bad.json").write_text("{nope", encoding="utf-8")
            with self.assertRaises(SkillError):
                load_skills(Path(tmp))

    def test_match_and_render(self):
        skills = load_skills()
        self.assertEqual(
            match_skill("帮我做一次项目巡检报告", skills).name,
            "project_inspection")
        self.assertEqual(
            match_skill("代码审查一下 src", skills).name, "code_review")
        self.assertIsNone(match_skill("今天天气怎么样", skills))
        rendered = render_arguments(
            skills["document_summary"], {"path": "docs/X.md"})
        self.assertEqual(rendered, [{"path": "docs/X.md"}])
        with self.assertRaises(SkillError):
            render_arguments(skills["document_summary"], {"evil": "1"})


class SkillExecutionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.service = AgentChatService(
            root=ROOT, data_dir=Path(self._tmp.name) / "data",
            registry_path=ROOT / "config" / "agents.json")

    def tearDown(self):
        self._tmp.cleanup()

    def test_chat_matches_and_runs_skill(self):
        reply = self.service.handle_text("帮我做一次项目巡检报告")
        self.assertEqual(reply.action, "skill")
        self.assertEqual(reply.tool_id, "skill:project_inspection")
        self.assertEqual(reply.status, "completed")
        self.assertEqual(reply.verdict, "PASS")
        self.assertIn("步骤3", reply.output)
        tasks = self.service.tasks.recent(1)
        self.assertEqual(tasks[0]["tool_id"],
                         "skill:project_inspection")

    def test_document_summary_skill_with_path(self):
        # document_summary 含 read_text（elevated），默认禁用；
        # 先验证拦截，再显式启用后执行（v0.5 技能门）。
        reply = self.service.handle_text("文档摘要 README.md")
        self.assertEqual(reply.status, "blocked_not_enabled")
        data_dir = Path(self._tmp.name) / "data"
        set_skill_enabled("document_summary", True, data_dir=data_dir)
        self.service = AgentChatService(
            root=ROOT, data_dir=data_dir,
            registry_path=ROOT / "config" / "agents.json")
        reply = self.service.handle_text("文档摘要 README.md")
        self.assertEqual(reply.tool_id, "skill:document_summary")
        self.assertEqual(reply.status, "completed")

    def test_skills_command(self):
        text = self.service.handle_command("/skills")
        self.assertIn("项目巡检报告", text)
        self.assertIn("代码审查", text)

    def test_cli_list_show(self):
        for argv, marker in ((["list"], "project_inspection"),
                             (["show", "code_review"], "代码审查")):
            proc = subprocess.run(
                [sys.executable, str(ROOT / "tools" / "skills.py"),
                 *argv], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn(marker, proc.stdout)

    def test_dashboard_skills_section(self):
        spec = importlib.util.spec_from_file_location(
            "dashboard", ROOT / "tools" / "dashboard.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as tmp:
            page = module.render_html(
                module.collect_dashboard(Path(tmp) / "data"))
        self.assertIn("智能体技能", page)
        self.assertIn("项目巡检报告", page)
        self.assertIn("document_summary", page)


if __name__ == "__main__":
    unittest.main()
