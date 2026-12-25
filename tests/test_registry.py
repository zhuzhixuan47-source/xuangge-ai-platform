import json
import tempfile
import unittest
from pathlib import Path

from xg_platform.registry import load_registry


class RegistryTests(unittest.TestCase):
    def test_loads_all_declared_roles(self):
        config = Path(__file__).parents[1] / "config" / "agents.json"
        registry = load_registry(config)
        self.assertEqual(len(registry), 7)
        self.assertIn("commander", registry)
        self.assertIn("safety_supervisor", registry)

    def test_rejects_duplicate_agent_ids(self):
        payload = {"schema_version": 1, "agents": [
            {"id": "commander", "mode": "orchestrator", "permissions": []},
            {"id": "commander", "mode": "orchestrator", "permissions": []},
            {"id": "safety_supervisor", "mode": "policy", "permissions": []},
        ]}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "agents.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_registry(path)


if __name__ == "__main__":
    unittest.main()
