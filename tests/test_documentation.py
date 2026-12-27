"""v1.0 文档完善测试：手册示例/架构/API 生成/迁移口径。

全部离线静态校验，不执行被检工具、不发网络请求、不启动
Listener/SCM。CLI 子进程 encoding=utf-8；sqlite closing 口径
由既有模块保持，本文件不打开数据库。
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.documentation import (  # noqa: E402
    check_documentation, extract_manual_examples,
    generate_api_reference, validate_manual_examples,
    write_api_reference)


def _mini_root(tmp: str) -> Path:
    """最小文档根：真实文档 + 工具/源码骨架，供篡改负例。"""
    root = Path(tmp)
    (root / "docs").mkdir(parents=True)
    (root / "tools").mkdir()
    (root / "src" / "xg_platform").mkdir(parents=True)
    for name in ("README.md", "CHANGELOG.md"):
        shutil.copyfile(ROOT / name, root / name)
    for name in ("USER_MANUAL.md", "ARCHITECTURE.md",
                 "API_REFERENCE.md", "MIGRATION_GUIDE.md",
                 "V1_LAUNCH_CHECKLIST.md", "RELEASE_CHECKLIST.md"):
        shutil.copyfile(ROOT / "docs" / name, root / "docs" / name)
    for tool in (ROOT / "tools").glob("*.py"):
        shutil.copyfile(tool, root / "tools" / tool.name)
    for module in (ROOT / "src" / "xg_platform").glob("*.py"):
        shutil.copyfile(
            module, root / "src" / "xg_platform" / module.name)
    return root


class ManualExampleTests(unittest.TestCase):
    def test_real_manual_all_tools_examples_valid(self):
        manual = (ROOT / "docs" / "USER_MANUAL.md").read_text(
            encoding="utf-8")
        result = validate_manual_examples(ROOT, manual)
        self.assertTrue(result["ok"], result["problems"])
        self.assertEqual(result["tools_documented"],
                         result["tools_total"])
        self.assertGreaterEqual(result["examples_checked"], 190)
        self.assertGreater(result["options_checked"], 50)
        self.assertGreater(result["subcommands_checked"], 100)

    def test_extract_examples_strips_comments_and_alternatives(self):
        examples = extract_manual_examples(
            "`py tools\\skills.py list\\|show` 说明\n"
            "py tools\\backup.py create # 注释 --bogus\n")
        self.assertEqual(examples[0]["tokens"], ["list|show"])
        self.assertEqual(examples[1]["options"], [])

    def test_bad_option_subcommand_and_missing_tool_detected(self):
        manual = (ROOT / "docs" / "USER_MANUAL.md").read_text(
            encoding="utf-8")
        bad = manual + "\npy tools\\backup.py frobnicate --nope\n" \
                       "py tools\\ghost.py check\n"
        result = validate_manual_examples(ROOT, bad)
        self.assertFalse(result["ok"])
        joined = " ".join(result["problems"])
        self.assertIn("frobnicate", joined)
        self.assertIn("--nope", joined)
        self.assertIn("ghost.py", joined)

    def test_undocumented_tool_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_root(tmp)
            (root / "tools" / "undocumented.py").write_text(
                "# stub\n", encoding="utf-8")
            result = check_documentation(root)
            self.assertFalse(result["ok"])
            self.assertTrue(any("undocumented.py" in p
                                for p in result["problems"]))


class ApiReferenceTests(unittest.TestCase):
    def test_generated_reference_covers_public_modules(self):
        text = generate_api_reference(ROOT)
        self.assertIn("自动生成", text)
        self.assertIn("## xg_platform.documentation", text)
        self.assertIn("check_documentation", text)
        self.assertIn("## xg_platform.acceptance", text)
        # 私有模块不构成稳定 API，不收录
        self.assertNotIn("## xg_platform._readonly_worker_entry", text)
        modules = [p for p in (ROOT / "src" / "xg_platform").glob("*.py")
                   if not p.name.startswith("_")]
        for module in modules:
            self.assertIn(f"## xg_platform.{module.stem}", text)

    def test_api_reference_fresh_and_deterministic(self):
        on_disk = (ROOT / "docs" / "API_REFERENCE.md").read_text(
            encoding="utf-8")
        self.assertEqual(on_disk, generate_api_reference(ROOT))
        self.assertEqual(generate_api_reference(ROOT),
                         generate_api_reference(ROOT))

    def test_write_api_reference_atomic_and_symlink_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_root(tmp)
            (root / "docs" / "API_REFERENCE.md").write_text(
                "stale\n", encoding="utf-8")
            result = write_api_reference(root)
            self.assertGreater(result["lines"], 100)
            self.assertTrue(check_documentation(root)["api_fresh"])
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_root(tmp)
            target = root / "docs" / "API_REFERENCE.md"
            target.unlink()
            try:
                target.symlink_to(root / "README.md")
            except (OSError, NotImplementedError):
                self.skipTest("symlink unavailable")
            with self.assertRaises(ValueError):
                write_api_reference(root)


class ArchitectureMigrationTests(unittest.TestCase):
    def test_real_documentation_check_passes(self):
        result = check_documentation(ROOT)
        self.assertTrue(result["ok"], result["problems"])
        self.assertTrue(result["api_fresh"])
        self.assertEqual(result["docs_checked"], 6)

    def test_architecture_current_not_stale(self):
        text = (ROOT / "docs" / "ARCHITECTURE.md").read_text(
            encoding="utf-8")
        for marker in ("交互层", "编排层", "安全层", "记忆与知识层",
                       "Guardian", "审批门", "不构成授权"):
            self.assertIn(marker, text)
        self.assertNotIn("实际工具执行链路尚未实现", text)
        self.assertNotIn("第一阶段基线", text)

    def test_migration_guide_covers_versions_and_rollback(self):
        text = (ROOT / "docs" / "MIGRATION_GUIDE.md").read_text(
            encoding="utf-8")
        for version in ("0.2", "0.3", "0.4", "0.5", "0.6", "0.7",
                        "0.8", "0.9", "1.0", "1.1"):
            self.assertIn(version, text)
        for marker in ("升级前备份", "回滚",
                       "--allow-unsigned-legacy", "重新 enable",
                       "检查点", "终身预算", "绝不自动重放",
                       "Windows 复验"):
            self.assertIn(marker, text)

    def test_broken_link_and_stale_api_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_root(tmp)
            readme = root / "README.md"
            readme.write_text(
                readme.read_text(encoding="utf-8")
                + "\n[坏链](docs/NOPE.md)\n", encoding="utf-8")
            (root / "docs" / "API_REFERENCE.md").write_text(
                "stale\n", encoding="utf-8")
            result = check_documentation(root)
            self.assertFalse(result["ok"])
            joined = " ".join(result["problems"])
            self.assertIn("NOPE.md", joined)
            self.assertIn("API_REFERENCE", joined)


class DocsCheckCliTests(unittest.TestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "docs_check.py"),
             *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120)

    def test_cli_check_text_and_json(self):
        proc = self._run("check")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("文档校验", proc.stdout)
        self.assertIn("手册覆盖工具", proc.stdout)
        proc = self._run("check", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["api_fresh"])

    def test_cli_generate_api_in_temp_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_root(tmp)
            (root / "docs" / "API_REFERENCE.md").write_text(
                "stale\n", encoding="utf-8")
            proc = self._run("generate-api", "--root", str(root),
                             "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertGreater(json.loads(proc.stdout)["lines"], 100)
            proc = self._run("check", "--root", str(root))
            self.assertEqual(proc.returncode, 0, proc.stdout)

    def test_cli_invalid_command_exit_2(self):
        proc = self._run("frobnicate")
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
