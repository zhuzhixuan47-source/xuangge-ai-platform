import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[1]
_spec = importlib.util.spec_from_file_location(
    "secret_scan", ROOT / "scripts" / "secret_scan.py")
secret_scan = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(secret_scan)


class SecretScanTests(unittest.TestCase):
    def test_fixture_vs_needs_review_and_no_raw_secret(self):
        fake = "sk-" + "A" * 32
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            (root / "tests" / "test_x.py").write_text(
                f'KEY = "{fake}"\n', encoding="utf-8")
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text(
                f'KEY = "{fake}"\n', encoding="utf-8")
            (root / "clean.md").write_text("无敏感内容\n", encoding="utf-8")
            report = secret_scan.scan_tree(root)
        self.assertEqual(report["files_scanned"], 3)
        self.assertGreaterEqual(report["fixture_hits"], 1)
        self.assertGreaterEqual(report["needs_review_hits"], 1)
        self.assertNotIn(fake, repr(report))

    def test_cli_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "clean.md").write_text("hello\n", encoding="utf-8")
            ok = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "secret_scan.py"),
                 "--root", tmp],
                capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            bad = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "secret_scan.py"),
                 "--root", str(root / "missing")],
                capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(bad.returncode, 2)


if __name__ == "__main__":
    unittest.main()
