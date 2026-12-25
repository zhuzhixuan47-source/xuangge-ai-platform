import tempfile
import unittest
from pathlib import Path

from xg_platform.memory_store import ProjectMemory


class ProjectMemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.memory = ProjectMemory(Path(self.temp.name) / "memory.sqlite3")

    def tearDown(self):
        self.temp.cleanup()

    def test_add_and_search_with_source_and_tags(self):
        item = self.memory.add(
            "architecture", "平台采用本地优先架构",
            source="docs/ARCHITECTURE.md", tags=["platform", "design"],
        )
        found = self.memory.search("本地优先")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["id"], item["id"])
        self.assertEqual(found[0]["source"], "docs/ARCHITECTURE.md")
        self.assertEqual(found[0]["tags"], ["platform", "design"])

    def test_category_filter(self):
        self.memory.add("decision", "保留旧量化项目", source="project decision")
        self.memory.add("architecture", "使用 SQLite", source="design note")
        self.assertEqual(len(self.memory.search("项目", category="decision")), 1)
        self.assertEqual(self.memory.search("SQLite", category="decision"), [])

    def test_rejects_missing_provenance_and_invalid_limit(self):
        with self.assertRaises(ValueError):
            self.memory.add("decision", "内容", source="")
        with self.assertRaises(ValueError):
            self.memory.search("内容", limit=0)

    def test_data_persists_after_reopen(self):
        self.memory.add("milestone", "基础框架测试通过", source="test report")
        reopened = ProjectMemory(Path(self.temp.name) / "memory.sqlite3")
        self.assertEqual(len(reopened.search("测试通过")), 1)


if __name__ == "__main__":
    unittest.main()
