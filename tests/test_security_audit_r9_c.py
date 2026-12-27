"""安全审计 R9 C 路回归：探针实测/docs 能力宣称/catalog/链接/doctor。"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.acceptance import daily_utility_probe  # noqa: E402
from xg_platform.documentation import (  # noqa: E402
    _Budget, _extract_links, _validate_links,
    check_documentation, generate_api_reference,
    validate_catalog_commands, validate_manual_examples,
    write_api_reference)
from xg_platform.doctor import collect_doctor  # noqa: E402
from xg_platform.local_console import collect_overview  # noqa: E402
from xg_platform.local_model_utility import (  # noqa: E402
    local_model_utility_probe)


class ProbeCoverageTests(unittest.TestCase):
    def test_daily_probe_exact_14_and_seed_reconcile(self):
        detail = daily_utility_probe()
        self.assertIn("内置 14 个", detail)
        self.assertIn("种子库数字对账", detail)
        self.assertIn("自定义模板无损坏", detail)

    def test_daily_probe_custom_error_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            data.mkdir()
            (data / "task_templates.json").write_text(
                "{坏了", encoding="utf-8")
            with self.assertRaises(AssertionError):
                daily_utility_probe(Path(tmp), data)

    def test_local_probe_four_templates_and_untested_wording(self):
        detail = local_model_utility_probe()
        self.assertIn("四模板各一例 Mock 实测", detail)
        self.assertIn("原文不入库", detail)
        self.assertIn("未测真实 Ollama", detail)


class DocumentationCapabilityTests(unittest.TestCase):
    def _minimal_root(self, tmp: str) -> Path:
        root = Path(tmp)
        (root / "docs").mkdir()
        (root / "src" / "xg_platform").mkdir(parents=True)
        (root / "tools").mkdir()
        for relative in ("README.md", "CHANGELOG.md",
                         "docs/USER_MANUAL.md",
                         "docs/ARCHITECTURE.md",
                         "docs/API_REFERENCE.md",
                         "docs/MIGRATION_GUIDE.md"):
            (root / relative).write_text(
                "# 文档\n当前版本：1.0.0\n1.0.0\n",
                encoding="utf-8")
        (root / "docs" / "API_REFERENCE.md").write_text(
            "# API\n\n## xg_platform.daily_utility\n\n"
            "## xg_platform.local_model_utility\n",
            encoding="utf-8")
        return root

    def test_missing_required_module_fails_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._minimal_root(tmp)
            result = check_documentation(root)
            self.assertFalse(result["ok"])
            self.assertTrue(any(
                "必需模块" in problem
                and "daily_utility" in problem
                for problem in result["problems"]))

    def test_generated_api_redacts_low_entropy_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._minimal_root(tmp)
            package = root / "src" / "xg_platform"
            (package / "daily_utility.py").write_text(
                '"""日常。password is hunter2secret"""\n'
                "def briefing():\n    pass\n",
                encoding="utf-8")
            (package / "local_model_utility.py").write_text(
                '"""模型。api_key=abcdef123456"""\n'
                "def probe():\n    pass\n",
                encoding="utf-8")
            content = generate_api_reference(root)
            self.assertNotIn("hunter2secret", content)
            self.assertNotIn("abcdef123456", content)
            result = write_api_reference(root)
            written = (root / "docs" / "API_REFERENCE.md") \
                .read_text(encoding="utf-8")
            self.assertNotIn("hunter2secret", written)
            self.assertEqual(result["problems"], [])

    def test_catalog_bogus_option_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(ROOT / "tools", root / "tools")
            quickstart = root / "tools" / "quickstart.py"
            text = quickstart.read_text(encoding="utf-8")
            text = text.replace(
                "py tools\\\\daily.py templates",
                "py tools\\\\daily.py templates --bogus-opt", 1)
            quickstart.write_text(text, encoding="utf-8")
            result = validate_catalog_commands(root)
            self.assertFalse(result["ok"])
            self.assertTrue(any("--bogus-opt" in problem
                                for problem in result["problems"]))

    def test_manual_choices_and_template_id_validated(self):
        manual = (
            "`py tools\\model.py ollama-template "
            "--template bogus --text x`\n"
            "`py tools\\daily.py template no_such_template`\n"
            "`py tools\\daily.py template-add --id my_check "
            "--title t --prompt p --risk bogus`\n")
        result = validate_manual_examples(
            ROOT, manual, check_coverage=False)
        self.assertFalse(result["ok"])
        joined = "；".join(result["problems"])
        self.assertIn("--template bogus", joined)
        self.assertIn("template no_such_template", joined)
        self.assertIn("--risk bogus", joined)
        self.assertGreaterEqual(result["choices_checked"], 3)

    def test_reference_and_href_links_fenced(self):
        text = ("[a][x]\n\n[x]: ../outside.md\n"
                '<a href="file:///etc/passwd">y</a>\n'
                '<img src="../outside.png">\n')
        links, _invalid, _truncated = _extract_links(text)
        self.assertIn("../outside.md", links)
        self.assertTrue(any(link.startswith("file:")
                            for link in links))
        self.assertIn("../outside.png", links)
        problems = _validate_links(
            ROOT, {"README.md": text}, _Budget())
        self.assertGreaterEqual(len(problems), 3)


class DoctorConsoleHonestyTests(unittest.TestCase):
    def test_doctor_daily_local_fail_and_untested_detail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            (data / "task_templates.json").write_text(
                "{坏了", encoding="utf-8")
            (data / "local_model_usage.sqlite3").write_bytes(
                b"not a database" * 16)
            report = collect_doctor(root, data)
            by_name = {c["name"]: c for c in report["checks"]}
            self.assertEqual(
                by_name["日常实用化（模板/简报）"]["status"],
                "fail")
            local = by_name["本地模型实用化（体检/模板/用量）"]
            self.assertEqual(local["status"], "fail")
            self.assertIn("未测真实 Ollama", local["detail"])
            self.assertIn("日常实用化入口", by_name)
            self.assertIn("本地模型实用化模块", by_name)

    def test_console_kpi_none_and_goals_total(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            (data / "agent_state.sqlite3").write_bytes(
                b"garbage" * 64)
            (data / "approvals.sqlite3").write_bytes(
                b"garbage" * 64)
            overview = collect_overview(root, data)
            self.assertIsNone(
                overview["home"]["unacknowledged_alerts"])
            self.assertIsNone(overview["alerts"]["unacknowledged"])
            self.assertIsNone(overview["approvals"]["pending"])
            self.assertIsNone(overview["goals_total"])
            page = (ROOT / "src" / "xg_platform"
                    / "local_console.py").read_text(
                        encoding="utf-8")
            self.assertIn("d.goals_total==null?'-'", page)
            self.assertIn("alerts.unacknowledged==null?'-'", page)

    def test_cli_docs_check_runs(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "docs_check.py"),
             "check", "--json"],
            cwd=ROOT, capture_output=True, encoding="utf-8",
            timeout=180)
        # API 参考待本轮重新生成前可能为 1；只断言不崩溃无堆栈。
        self.assertIn(result.returncode, (0, 1))
        self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
