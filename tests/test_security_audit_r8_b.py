"""安全审计 R8 B 路回归：documentation/docs_check/doctor 围栏。

覆盖围栏限长读（FIFO/符号链接/超限/编码）、链接线性扫描与
围栏、API 生成转义脱敏、坏模块不 fail-open、手册示例绕过、
README/CHANGELOG 版本、写路径 TOCTOU/junction、generate-api
非法 root、problems 清洗截断、文档密钥扫描、doctor 清洗与
未实测文案。全部离线，不启动 Listener/SCM、不联网；子进程
encoding=utf-8，sqlite 用 closing，symlink 不可用时 skip，
FIFO 用例仅 POSIX。
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform import __version__  # noqa: E402
from xg_platform.doctor import (  # noqa: E402
    _clean as doctor_clean, _environment_checks, _read_text,
    collect_doctor)
from xg_platform.documentation import (  # noqa: E402
    _extract_links, _read_diag, check_documentation,
    extract_manual_examples, generate_api_reference,
    validate_manual_examples, write_api_reference)

FAKE_SECRET = "sk-" + "A" * 32


def _mini_root(tmp: str) -> Path:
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


def _symlink_or_skip(case: unittest.TestCase, link: Path,
                     target: Path) -> None:
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        case.skipTest("symlink unavailable (Windows)")


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(ROOT / "tools" / "docs_check.py"), *args],
        capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=120)


class FencedReadTests(unittest.TestCase):
    def test_diag_distinguishes_missing_encoding_oversize(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(
                _read_diag(root / "nope.md", root)[1], "missing")
            bad = root / "bad.md"
            bad.write_bytes(b"\xff\xfe\x00bad")
            self.assertEqual(_read_diag(bad, root)[1], "encoding")
            big = root / "big.md"
            big.write_bytes(b"x" * (4 * 1024 * 1024 + 1))
            self.assertEqual(_read_diag(big, root)[1], "oversize")
            self.assertEqual(_read_diag(root, root)[1], "non_regular")

    def test_symlink_and_dev_zero_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside.md"
            outside.write_text("secret\n", encoding="utf-8")
            link = root / "link.md"
            _symlink_or_skip(self, link, outside)
            text, diag, _ = _read_diag(link, root)
            self.assertEqual((text, diag), ("", "symlink"))
            if Path("/dev/zero").exists():
                self.assertEqual(
                    _read_diag(Path("/dev/zero"))[1], "non_regular")

    @unittest.skipUnless(os.name == "posix", "FIFO 仅 POSIX")
    def test_fifo_does_not_hang(self):
        with tempfile.TemporaryDirectory() as tmp:
            fifo = Path(tmp) / "doc.md"
            os.mkfifo(fifo)
            started = time.monotonic()
            self.assertEqual(_read_diag(fifo, Path(tmp))[1],
                             "non_regular")
            self.assertLess(time.monotonic() - started, 5)
            self.assertIsNone(_read_text(fifo))

    def test_parent_symlink_escape_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            outside = Path(tmp) / "outside"
            outside.mkdir()
            (outside / "USER_MANUAL.md").write_text(
                "x", encoding="utf-8")
            _symlink_or_skip(self, root / "docs", outside)
            self.assertEqual(
                _read_diag(root / "docs" / "USER_MANUAL.md", root)[1],
                "symlink")


class LinkTests(unittest.TestCase):
    def test_extract_links_linear_on_adversarial_input(self):
        for payload in ("[" * 131072, "](" * 65536,
                        "[a](" * 32768):
            started = time.monotonic()
            links, _invalid, _trunc = _extract_links(payload)
            self.assertLess(time.monotonic() - started, 2)
            self.assertLessEqual(len(links), 2000)

    def test_link_fence_and_anchor_and_query_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_root(tmp)
            readme = root / "README.md"
            readme.write_text(
                readme.read_text(encoding="utf-8") + "\n".join([
                    "",
                    "[外](../outside.md)",
                    "[编码外](docs/%2e%2e/%2e%2e/outside.md)",
                    "[绝对](/etc/passwd)",
                    "[盘符](C:/Windows/win.ini)",
                    "[file](file:///etc/passwd)",
                    "[js](javascript:alert(1))",
                    "[目录](docs)",
                    "[缺失](docs/NOPE.md?token=should-not-echo)",
                    "[坏锚](docs/USER_MANUAL.md#不存在的锚点xyz)",
                    "[外链](https://example.com/x?token=ok)",
                    "[邮件](mailto:a@example.com)",
                ]) + "\n", encoding="utf-8")
            result = check_documentation(root)
            joined = "\n".join(result["problems"])
            self.assertFalse(result["ok"])
            for marker in ("越出项目根", "绝对路径", "scheme 不允许",
                           "非普通文件", "链接不存在", "锚点不存在"):
                self.assertIn(marker, joined)
            self.assertNotIn("should-not-echo", joined)
            self.assertNotIn("example.com", joined)

    def test_good_anchor_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_root(tmp)
            manual = root / "docs" / "USER_MANUAL.md"
            manual.write_text(
                manual.read_text(encoding="utf-8")
                + "\n## 锚点测试标题\n",
                encoding="utf-8")
            readme = root / "README.md"
            readme.write_text(
                readme.read_text(encoding="utf-8")
                + "\n[手册](docs/USER_MANUAL.md#锚点测试标题)\n",
                encoding="utf-8")
            # 隔离其他路并发改模块造成的 API 漂移
            write_api_reference(root)
            result = check_documentation(root)
            self.assertTrue(result["ok"], result["problems"])


class ApiGenerationTests(unittest.TestCase):
    def test_docstring_and_default_secret_neutralized(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = root / "src" / "xg_platform"
            package.mkdir(parents=True)
            (package / "evil.py").write_text(
                '"""<script>alert(1)</script> [x](javascript:evil)'
                ' `code` ' + FAKE_SECRET + '"""\n\n'
                "def f(key: str = '" + FAKE_SECRET + "', *,"
                " n: int = 3) -> None:\n"
                '    """<b>bold</b> [y](http://evil)"""\n',
                encoding="utf-8")
            text = generate_api_reference(root)
            self.assertNotIn("<script>", text)
            self.assertIn("&lt;script&gt;", text)
            self.assertNotIn(FAKE_SECRET, text)
            self.assertIn("f(key: str=…, *, n: int=…)", text)
            self.assertNotIn("](javascript:", text)
            self.assertNotIn("](http://evil)", text)

    def test_module_stem_escaped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = root / "src" / "xg_platform"
            package.mkdir(parents=True)
            try:
                (package / "bad[name](x).py").write_text(
                    '"""m."""\n', encoding="utf-8")
            except OSError:
                self.skipTest("filename unavailable")
            text = generate_api_reference(root)
            self.assertIn(r"bad\[name\]\(x\)", text)

    def test_bad_modules_fail_check_after_generate(self):
        for name, payload in (
                ("broken.py", "def broken(:\n"),
                ("badenc.py", None),
                ("huge.py", "x = '" + "A" * (4 * 1024 * 1024) + "'\n")):
            with tempfile.TemporaryDirectory() as tmp:
                root = _mini_root(tmp)
                target = root / "src" / "xg_platform" / name
                if payload is None:
                    target.write_bytes(b"\xff\xfe bad")
                else:
                    target.write_text(payload, encoding="utf-8")
                result = write_api_reference(root)
                self.assertTrue(result["problems"], name)
                checked = check_documentation(root)
                self.assertFalse(checked["ok"], name)
                self.assertTrue(checked["api_problems"], name)
                self.assertTrue(checked["api_fresh"], name)

    def test_generate_api_invalid_root_no_tree_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nope"
            proc = _run_cli("generate-api", "--root", str(missing))
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse(missing.exists())
            empty = Path(tmp) / "empty"
            empty.mkdir()
            proc = _run_cli("generate-api", "--root", str(empty))
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse((empty / "docs").exists())
            zero = Path(tmp) / "zero"
            (zero / "src" / "xg_platform").mkdir(parents=True)
            proc = _run_cli("generate-api", "--root", str(zero))
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse((zero / "docs").exists())

    def test_write_refuses_docs_symlink_junction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_root(tmp)
            outside = Path(tmp) / "outside"
            outside.mkdir()
            shutil.rmtree(root / "docs")
            _symlink_or_skip(self, root / "docs", outside)
            with self.assertRaises(ValueError):
                write_api_reference(root)
            self.assertFalse((outside / "API_REFERENCE.md").exists())

    def test_cli_generate_bad_module_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_root(tmp)
            (root / "src" / "xg_platform" / "broken.py").write_text(
                "def broken(:\n", encoding="utf-8")
            proc = _run_cli("generate-api", "--root", str(root),
                            "--json")
            self.assertEqual(proc.returncode, 1, proc.stdout)
            self.assertTrue(json.loads(proc.stdout)["problems"])


class ManualExampleTests(unittest.TestCase):
    def test_extract_python_slashes_and_spaces(self):
        examples = extract_manual_examples(
            "python tools/backup.py list\n"
            "py   tools\\backup.py   create\n"
            "python3 tools/backup.py verify x\n"
            "py -3 tools\\backup.py list\n")
        self.assertEqual([e["tool"] for e in examples],
                         ["backup.py"] * 4)
        self.assertEqual(examples[0]["tokens"], ["list"])

    def test_bypasses_still_validated(self):
        manual = (
            "py tools\\backup.py create --text a#b --bogus1\n"
            "py tools\\backup.py create。--bogus2\n"
            "py tools\\backup.py create（说明）--bogus3\n"
            "py tools\\backup.py create # 注释 --not-an-option\n")
        result = validate_manual_examples(ROOT, manual)
        joined = " ".join(result["problems"])
        for option in ("--bogus1", "--bogus2", "--bogus3"):
            self.assertIn(option, joined)
        self.assertNotIn("--not-an-option", joined)

    def test_short_option_validated_against_declaration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir()
            (root / "tools" / "mini.py").write_text(
                "import argparse\n"
                "p = argparse.ArgumentParser()\n"
                "p.add_argument('-v', action='store_true')\n"
                "p.add_argument('--mode', choices=('fast', 'slow'))\n"
                "p.add_argument('command', choices=('run', 'stop'))\n",
                encoding="utf-8")
            ok = validate_manual_examples(
                root, "py tools\\mini.py run -v\n")
            self.assertTrue(ok["ok"], ok["problems"])
            bad = validate_manual_examples(
                root, "py tools\\mini.py run -x\n"
                      "py tools\\mini.py fast\n")
            joined = " ".join(bad["problems"])
            self.assertIn("-x", joined)
            # 选项 choices 值不当子命令
            self.assertIn("fast", joined)

    def test_dispatch_literal_is_not_a_declaration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tools").mkdir()
            (root / "tools" / "mini.py").write_text(
                "import argparse, sys\n"
                "p = argparse.ArgumentParser()\n"
                "sub = p.add_subparsers(dest='command')\n"
                "sub.add_parser('real')\n"
                "if sys.argv[1:] and sys.argv[1] == 'frobnicate':\n"
                "    pass\n",
                encoding="utf-8")
            result = validate_manual_examples(
                root, "py tools\\mini.py frobnicate\n")
            self.assertIn("frobnicate", " ".join(result["problems"]))

    def test_health_and_docs_check_choices_checked(self):
        bad = validate_manual_examples(
            ROOT, "py tools\\health.py bogus-sub\n"
                  "py tools\\docs_check.py bogus-sub\n")
        self.assertIn("bogus-sub", " ".join(bad["problems"]))
        good = validate_manual_examples(
            ROOT, "py tools\\health.py verify-chains\n"
                  "py tools\\health.py\n"
                  "py tools\\docs_check.py check\n"
                  "py tools\\docs_check.py generate-api\n")
        self.assertFalse(
            [p for p in good["problems"] if "bogus" in p
             or "子命令不存在" in p], good["problems"])

    def test_problems_capped_with_total(self):
        manual = "\n".join(
            f"py tools\\ghost{i}.py check" for i in range(300))
        result = validate_manual_examples(ROOT, manual)
        self.assertEqual(len(result["problems"]), 200)
        self.assertGreater(result["problems_total"], 200)
        self.assertTrue(result["problems_truncated"])


class DocumentationCheckTests(unittest.TestCase):
    def test_readme_changelog_version_and_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_root(tmp)
            readme = root / "README.md"
            readme.write_text(
                readme.read_text(encoding="utf-8").replace(
                    f"当前版本：{__version__}", "当前版本：0.0.1"),
                encoding="utf-8")
            (root / "CHANGELOG.md").write_text(
                "# 变更日志\n\n无版本。\n", encoding="utf-8")
            result = check_documentation(root)
            joined = " ".join(result["problems"])
            self.assertIn("README 当前版本", joined)
            self.assertIn("CHANGELOG 未记录当前版本", joined)
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_root(tmp)
            (root / "README.md").write_text("  \n", encoding="utf-8")
            result = check_documentation(root)
            self.assertIn("README.md 为空文件",
                          " ".join(result["problems"]))

    def test_secret_scan_reports_position_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_root(tmp)
            readme = root / "README.md"
            readme.write_text(
                readme.read_text(encoding="utf-8")
                + f"\nkey {FAKE_SECRET}\n"
                + "aws AKIA" + "B" * 16 + "\n"
                + "-----BEGIN PRIVATE KEY-----\n",
                encoding="utf-8")
            result = check_documentation(root)
            joined = "\n".join(result["problems"])
            self.assertIn("README.md:", joined)
            self.assertIn("疑似密钥", joined)
            self.assertNotIn(FAKE_SECRET, joined)
            self.assertNotIn("AKIA" + "B" * 16, joined)

    def test_problems_sanitized_bidi_zero_width(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _mini_root(tmp)
            readme = root / "README.md"
            readme.write_text(
                readme.read_text(encoding="utf-8")
                + "\n[x](docs/NOPE\u202e\u200b.md)\n",
                encoding="utf-8")
            result = check_documentation(root)
            for problem in result["problems"]:
                self.assertNotIn("\u202e", problem)
                self.assertNotIn("\u200b", problem)


class DoctorTests(unittest.TestCase):
    def test_clean_strips_bidi_and_zero_width(self):
        cleaned = doctor_clean("a\u202eb\u200bc\u2066d\x01e")
        for ch in ("\u202e", "\u200b", "\u2066", "\x01"):
            self.assertNotIn(ch, cleaned)

    def test_read_text_fenced(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "real.md"
            real.write_text("内容", encoding="utf-8")
            self.assertEqual(_read_text(real), "内容")
            link = root / "link.md"
            _symlink_or_skip(self, link, real)
            self.assertIsNone(_read_text(link))
            big = root / "big.md"
            big.write_bytes(b"x" * (4 * 1024 * 1024 + 1))
            self.assertIsNone(_read_text(big))

    def test_document_existence_fenced(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            target = root / "target.md"
            target.write_text("x", encoding="utf-8")
            _symlink_or_skip(
                self, root / "docs" / "USER_MANUAL.md", target)
            checks = _environment_checks(root)
            manual = next(c for c in checks
                          if c["name"] == "用户手册")
            self.assertEqual(manual["status"], "fail")
            self.assertIn("符号链接", manual["detail"])

    def test_production_wording_unmeasured(self):
        source = (ROOT / "src" / "xg_platform" / "doctor.py") \
            .read_text(encoding="utf-8")
        self.assertNotIn("批准未下、生产未启动", source)
        self.assertIn("未实测", source)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            with closing(sqlite3.connect(
                    data / "probe.sqlite3")) as db:
                db.execute("CREATE TABLE t (x INTEGER)")
                db.commit()
            report = collect_doctor(root, data)
            listener = next(
                c for c in report["checks"]
                if c["name"] == "生产 Listener/SCM")
            self.assertIn("未实测", listener["detail"])
            self.assertNotIn("已核实未启动", listener["detail"]
                             .replace("不代表已核实未启动", ""))


if __name__ == "__main__":
    unittest.main()
