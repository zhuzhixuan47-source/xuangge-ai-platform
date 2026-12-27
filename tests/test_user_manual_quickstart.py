"""用户手册与新手引导测试：手册章节/命令覆盖、quickstart 体检与演示。

全部离线：临时目录演示只读任务，不发外部请求，不启动 Listener/SCM。
CLI 子进程 encoding=utf-8。
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

import quickstart  # noqa: E402

MANUAL = ROOT / "docs" / "USER_MANUAL.md"
README = ROOT / "README.md"

REQUIRED_SECTIONS = (
    "快速开始", "对话入口", "本地 Web 控制台", "仪表盘", "技能",
    "自主目标", "任务队列", "自动化规则", "插件", "健康",
    "审批", "定时调度", "备份与恢复", "知识库", "命令速查表",
    "安全边界",
)

REQUIRED_COMMANDS = (
    "tools\\quickstart.py", "tools\\agent_chat.py", "tools\\console.py",
    "tools\\dashboard.py", "tools\\skills.py", "tools\\goals.py",
    "tools\\queue.py", "tools\\rules.py", "tools\\plugins.py",
    "tools\\health.py", "tools\\approvals.py", "tools\\backup.py",
    "tools\\agent_scheduler.py", "tools\\knowledge.py",
    "tools\\documents.py", "tools\\evaluate.py",
    "tools\\platform_status.py", "tools\\model.py",
    "tools\\benchmark.py",
)


class UserManualTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manual = MANUAL.read_text(encoding="utf-8")
        cls.readme = README.read_text(encoding="utf-8")

    def test_manual_exists_with_key_sections(self):
        self.assertTrue(MANUAL.is_file())
        for section in REQUIRED_SECTIONS:
            self.assertIn(section, self.manual, f"手册缺章节：{section}")

    def test_manual_covers_all_cli_commands(self):
        for command in REQUIRED_COMMANDS:
            self.assertIn(command, self.manual, f"手册缺命令：{command}")
            # 手册里写的工具必须真实存在，防文档漂移
            tool = command.split("\\")[-1]
            self.assertTrue((ROOT / "tools" / tool).is_file(),
                            f"手册引用了不存在的工具：{tool}")

    def test_manual_states_safety_boundaries(self):
        for phrase in ("零成本", "Listener", "审批门", "提币",
                       "不构成授权", "绝不自动重放"):
            self.assertIn(phrase, self.manual)

    def test_quickstart_catalog_matches_manual(self):
        for _group, items in quickstart.COMMAND_CATALOG:
            for command, _desc in items:
                tool = command.split()[1]  # py tools\xxx.py ...
                self.assertIn(tool, self.manual,
                              f"quickstart 命令未进手册：{tool}")

    def test_readme_current_status_and_quickstart(self):
        self.assertIn("2353", self.readme)
        self.assertIn("Windows 全量复验", self.readme)
        self.assertIn("42/42", self.readme)
        self.assertIn("1.0.0", self.readme)
        self.assertIn("quickstart", self.readme)
        self.assertIn("USER_MANUAL", self.readme)
        self.assertIn("能力清单", self.readme)
        self.assertIn("安全边界", self.readme)
        # README 必须是干净 UTF-8 中文，不再是历史乱码
        self.assertIn("轩哥 AI 智能体平台", self.readme)


class QuickstartTests(unittest.TestCase):
    def _make_root(self, tmp: str) -> Path:
        root = Path(tmp)
        (root / "config").mkdir(parents=True)
        (root / "src" / "xg_platform").mkdir(parents=True)
        (root / "tools").mkdir()
        (root / "docs").mkdir()
        (root / "config" / "agents.json").write_text(
            (ROOT / "config" / "agents.json").read_text(encoding="utf-8"),
            encoding="utf-8")
        (root / "README.md").write_text("# 测试项目\n", encoding="utf-8")
        (root / "docs" / "USER_MANUAL.md").write_text(
            "# 手册\n", encoding="utf-8")
        (root / "tools" / "agent_chat.py").write_text(
            "# stub\n", encoding="utf-8")
        return root

    def test_collect_env_health_and_demo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_root(tmp)
            data = quickstart.collect_quickstart(
                root, root / "data", demo=True)
            self.assertTrue(data["env_ok"])
            self.assertIsNotNone(data["health"]["score"])
            self.assertIsNotNone(data["demo"])
            self.assertEqual(data["demo"]["status"], "completed")
            self.assertTrue(data["commands"])
            text = quickstart.format_quickstart(data)
            for phrase in ("环境体检", "平台健康", "演示一轮只读任务",
                           "命令速查", "安全边界", "quickstart"):
                self.assertIn(phrase, text)

    def test_collect_no_demo_and_missing_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)  # 空目录：必需项缺失
            data = quickstart.collect_quickstart(
                root, root / "data", demo=True)
            self.assertFalse(data["env_ok"])
            self.assertIsNone(data["demo"])  # 环境不合格不跑演示
            data2 = quickstart.collect_quickstart(
                ROOT, Path(tmp) / "data2", demo=False)
            self.assertTrue(data2["env_ok"])
            self.assertIsNone(data2["demo"])

    def test_cli_text_and_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._make_root(tmp)
            base = [sys.executable, str(ROOT / "tools" / "quickstart.py"),
                    "--root", str(root), "--data-dir", str(root / "data")]
            proc = subprocess.run(base, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace",
                                  timeout=120)
            # R7: 健康 critical 时退出码 1（迷你根在低磁盘 tmpfs 可触发）
            self.assertIn(proc.returncode, (0, 1), proc.stderr)
            self.assertIn("新手引导", proc.stdout)
            self.assertIn("健康分", proc.stdout)
            self.assertIn("命令速查", proc.stdout)
            proc = subprocess.run(base + ["--no-demo", "--json"],
                                  capture_output=True, text=True,
                                  encoding="utf-8", errors="replace",
                                  timeout=120)
            self.assertIn(proc.returncode, (0, 1), proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(
                proc.returncode,
                1 if payload["health"].get("status") == "critical" else 0)
            self.assertTrue(payload["env_ok"])
            self.assertIsNone(payload["demo"])
            self.assertEqual(payload["manual"], "docs/USER_MANUAL.md")


if __name__ == "__main__":
    unittest.main()
