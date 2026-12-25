"""Local dashboard generator tests (static HTML, offline)."""
import importlib.util
import json
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.candle_data import save_candles  # noqa: E402
from xg_platform.paper_trading import (  # noqa: E402
    PaperAccount, generate_sample_candles)


def _load_dashboard():
    spec = importlib.util.spec_from_file_location(
        "dashboard", ROOT / "tools" / "dashboard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dashboard = _load_dashboard()

# Inline <script> (clock) is allowed; external references are not.
EXTERNAL_MARKERS = ("<link", "src=", "href=", "@import",
                    "url(", "http://", "https://cdn", "fonts.")


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data = Path(self._tmp.name) / "data"
        self.data.mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _render(self):
        return dashboard.render_html(
            dashboard.collect_dashboard(self.data))

    def test_empty_data_degrades_gracefully(self):
        page = self._render()
        for marker in ("轩哥AI智能体平台", "平台状态", "测试基线",
                       "生产 Listener", "未启动", "SCM",
                       "模型 provider", "OKX 只读骨架",
                       "模拟账户", "未启用", "策略回测对比", "暂无数据",
                       "最近审计", "暂无审计", "非实盘", "生成时间",
                       "COMMAND DECK", "测试基线 TESTS", "模拟权益",
                       "审计记录 AUDIT", 'id="clock"'):
            self.assertIn(marker, page)

    def test_no_external_resources(self):
        page = self._render()
        for marker in EXTERNAL_MARKERS:
            self.assertNotIn(marker, page)
        # The provider base URL is shown as text, never as a resource.
        self.assertIn("api.meta.ai", page)

    def test_paper_account_and_backtest_rendered(self):
        account = PaperAccount(initial_cash=10_000.0)
        account.on_price("BTC-USDT-SWAP", 50_000.0)
        account.place_order(symbol="BTC-USDT-SWAP", side="buy",
                            qty=0.1, leverage=2.0)
        folder = self.data / "paper_trading"
        folder.mkdir()
        (folder / "default.json").write_text(
            json.dumps(account.to_dict()), encoding="utf-8")
        save_candles(generate_sample_candles(count=200, seed=42),
                     "BTC-USDT-SWAP", "1H",
                     directory=self.data / "candles")
        page = self._render()
        for marker in ("default", "权益", "BTC-USDT-SWAP", "持仓",
                       "强平价估算", "ma_cross(5,20)",
                       "rsi_reversion(14,30,55)", "breakout(20,10)",
                       "buy_and_hold(ref)", "<svg", "<polyline",
                       "200 根"):
            self.assertIn(marker, page)
        self.assertNotIn("暂无数据", page)

    def test_corrupt_files_degrade_not_crash(self):
        (self.data / "paper_trading").mkdir()
        (self.data / "paper_trading" / "broken.json").write_text(
            "{not json", encoding="utf-8")
        (self.data / "candles").mkdir()
        (self.data / "candles" / "junk.json").write_text(
            "[]", encoding="utf-8")
        page = self._render()
        self.assertIn("读取失败", page)
        self.assertIn("已跳过", page)

    def test_audit_summary_rendered(self):
        db_path = self.data / "tool_audit.sqlite3"
        with closing(sqlite3.connect(db_path)) as db:
            db.execute(
                "CREATE TABLE tool_audit (audit_id TEXT, at TEXT, "
                "agent_id TEXT, tool_id TEXT, capability TEXT, "
                "status TEXT)")
            db.execute(
                "INSERT INTO tool_audit VALUES ('a1', "
                "'2026-12-25T20:00:00', 'quant_research', 'paper.trade', "
                "'paper.trade', 'ok')")
            db.commit()
        page = self._render()
        self.assertIn("paper.trade", page)
        self.assertIn("quant_research", page)
        self.assertIn("共 1 行", page)

    def test_generate_writes_file_and_cli_runs(self):
        output = dashboard.generate(self.data)
        self.assertEqual(output, self.data / "dashboard.html")
        self.assertIn("本地仪表盘", output.read_text(encoding="utf-8"))
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "dashboard.py"),
             "--data-dir", str(self.data)],
            capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("dashboard.html", proc.stdout)


if __name__ == "__main__":
    unittest.main()
