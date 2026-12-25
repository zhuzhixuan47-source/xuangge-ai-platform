import json
import tempfile
import unittest
from pathlib import Path

from xg_platform.memory_store import ProjectMemory
from xg_platform.shared_memory import SharedMemoryService


class SharedMemoryAccessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.registry = self.root / "agents.json"
        self.registry.write_text(json.dumps({
            "schema_version": 1,
            "agents": [
                {"id": "commander", "name": "总指挥", "enabled": True,
                 "mode": "orchestrator", "permissions": ["memory.read", "memory.write"]},
                {"id": "safety_supervisor", "name": "安全监督", "enabled": True,
                 "mode": "policy", "permissions": ["memory.read"]},
                {"id": "engineering", "name": "研发工程", "enabled": False,
                 "mode": "specialist", "permissions": ["memory.read", "memory.write"]},
            ],
        }), encoding="utf-8")
        self.memory = ProjectMemory(self.root / "memory.sqlite3")
        self.service = SharedMemoryService(self.registry, self.memory)

    def tearDown(self):
        self.temp.cleanup()

    def test_commander_can_add_and_search_with_provenance(self):
        item = self.service.add("commander", "decision", "只允许显式写入",
                                source="user-approved project note")
        found = self.service.search("commander", "显式写入")
        self.assertEqual(found[0]["id"], item["id"])
        self.assertEqual(found[0]["source"], "user-approved project note")

    def test_policy_can_read_but_cannot_write(self):
        self.service.add("commander", "decision", "记忆内容", source="test")
        self.assertEqual(len(self.service.search("safety_supervisor", "记忆内容")), 1)
        with self.assertRaises(PermissionError):
            self.service.add("safety_supervisor", "decision", "越权写入", source="test")

    def test_disabled_specialist_is_denied_even_with_declared_permission(self):
        with self.assertRaises(PermissionError):
            self.service.search("engineering", "anything")
        with self.assertRaises(PermissionError):
            self.service.add("engineering", "decision", "内容", source="test")

    def test_unknown_agent_is_denied(self):
        with self.assertRaises(PermissionError):
            self.service.search("not_registered", "anything")

    def test_read_only_api_respects_limit_validation(self):
        with self.assertRaises(ValueError):
            self.service.list_recent("commander", limit=0)


if __name__ == "__main__":
    unittest.main()
