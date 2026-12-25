from __future__ import annotations
import ast
import unittest
from pathlib import Path


class PipeArchitectureTests(unittest.TestCase):
    def test_production_runtime_does_not_import_legacy_overlapped_prototype(self):
        root = Path(__file__).resolve().parents[1] / "src" / "xg_platform"
        offenders = []
        for path in root.glob("*.py"):
            if path.name == "windows_overlapped_pipe.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == ".windows_overlapped_pipe":
                    offenders.append(f"{path.name}:{node.lineno}")
                elif isinstance(node, ast.ImportFrom) and node.module == "windows_overlapped_pipe":
                    offenders.append(f"{path.name}:{node.lineno}")
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.endswith("windows_overlapped_pipe"):
                            offenders.append(f"{path.name}:{node.lineno}")
        self.assertEqual([], offenders, "production runtime must not depend on the legacy prototype")

    def test_gateway_uses_canonical_connection_and_transport(self):
        root = Path(__file__).resolve().parents[1] / "src" / "xg_platform"
        gateway = (root / "windows_gateway_host_adapter.py").read_text(encoding="utf-8-sig")
        self.assertIn("from .windows_pipe_connection import Win32PipeConnection", gateway)
        self.assertIn("from .windows_pipe_transport import Win32OverlappedTransport", gateway)
        self.assertNotIn("windows_overlapped_pipe", gateway)


if __name__ == "__main__":
    unittest.main()
