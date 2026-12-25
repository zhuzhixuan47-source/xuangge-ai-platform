import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from xg_platform import project_readonly_handlers as handlers


class ProjectReadonlyHandlerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "docs").mkdir()
        (self.root / "docs" / "note.md").write_text("hello", encoding="utf-8")
        (self.root / "test-results").mkdir()
        (self.root / "test-results" / "run.txt").write_text("5 passed", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def call_with_root(self, fn, args):
        with patch.object(handlers, "PROJECT_ROOT", self.root):
            return json.loads(fn(args))

    def test_lists_only_safe_project_entries(self):
        result = self.call_with_root(handlers.list_directory, {"path": "docs"})
        self.assertEqual(result["entries"][0]["name"], "note.md")

    def test_reads_utf8_text(self):
        result = self.call_with_root(handlers.read_text, {"path": "docs/note.md"})
        self.assertEqual(result["content"], "hello")
        self.assertEqual(result["size_bytes"], 5)

    def test_reads_only_test_result_area(self):
        result = self.call_with_root(handlers.read_test_result, {"path": "test-results/run.txt"})
        self.assertEqual(result["content"], "5 passed")
        with self.assertRaises(handlers.ReadOnlyHandlerError):
            self.call_with_root(handlers.read_test_result, {"path": "docs/note.md"})

    def test_rejects_traversal_absolute_and_hidden_paths(self):
        for value in ("../outside.txt", "C:/outside.txt", ".env", "docs/../note.md"):
            with self.subTest(value=value), self.assertRaises(handlers.ReadOnlyHandlerError):
                with patch.object(handlers, "PROJECT_ROOT", self.root):
                    handlers.read_text({"path": value})

    def test_rejects_win32_trailing_dot_and_space_aliases(self):
        for value in ("secrets.", "credentials ", "node_modules.", "venv."):
            with self.subTest(value=value), self.assertRaises(handlers.ReadOnlyHandlerError):
                with patch.object(handlers, "PROJECT_ROOT", self.root):
                    handlers._resolve_project_path(value)

    def test_rejects_symlink_escape(self):
        outside = self.root.parent / (self.root.name + "_outside.txt")
        outside.write_text("secret", encoding="utf-8")
        link = self.root / "docs" / "escape.txt"
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError):
            outside.unlink(missing_ok=True)
            self.skipTest("symlink creation unavailable")
        try:
            with patch.object(handlers, "PROJECT_ROOT", self.root):
                with self.assertRaises(handlers.ReadOnlyHandlerError):
                    handlers.read_text({"path": "docs/escape.txt"})
        finally:
            link.unlink(missing_ok=True)
            outside.unlink(missing_ok=True)

    def test_rejects_oversized_file(self):
        big = self.root / "docs" / "big.txt"
        big.write_bytes(b"x" * (handlers.MAX_TEXT_BYTES + 1))
        with patch.object(handlers, "PROJECT_ROOT", self.root):
            with self.assertRaises(handlers.ReadOnlyHandlerError):
                handlers.read_text({"path": "docs/big.txt"})

    def test_rejects_unexpected_arguments(self):
        with patch.object(handlers, "PROJECT_ROOT", self.root):
            with self.assertRaises(handlers.ReadOnlyHandlerError):
                handlers.list_directory({"path": "docs", "recursive": True})


if __name__ == "__main__":
    unittest.main()
