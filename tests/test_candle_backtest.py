"""Candle import (mock transport) + multi-strategy backtest tests."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.candle_data import (  # noqa: E402
    CandleDataError, build_candles_url, fetch_candles, load_candles,
    parse_candle_rows, save_candles)
from xg_platform.paper_trading import (  # noqa: E402
    Candle, generate_sample_candles)
from xg_platform.strategies import (  # noqa: E402
    Breakout, RsiMeanReversion, compare_strategies,
    parameter_sensitivity)


def _row(ts, close, confirm="1"):
    return [str(ts), str(close), str(close * 1.01), str(close * 0.99),
            str(close), "1", "1", "1", confirm]


def _payload(rows):
    return json.dumps({"code": "0", "msg": "", "data": rows})


class CandleImportTests(unittest.TestCase):
    def test_url_allowlist(self):
        url = build_candles_url("BTC-USDT-SWAP", "1H", after=123)
        self.assertIn("instId=BTC-USDT-SWAP", url)
        self.assertIn("after=123", url)
        for bad in (("BTC-USDT", "1H"), ("BTC-USDT-SWAP", "3H"),
                    ("../etc", "1H")):
            with self.assertRaises(CandleDataError):
                build_candles_url(*bad)

    def test_parse_drops_unconfirmed_and_sorts(self):
        candles = parse_candle_rows(json.loads(_payload([
            _row(3000, 103), _row(2000, 102), _row(1000, 101, "0")])))
        self.assertEqual([c.ts for c in candles], [2000, 3000])

    def test_parse_rejects_error_code_and_garbage(self):
        with self.assertRaises(CandleDataError):
            parse_candle_rows({"code": "51001", "data": []})
        with self.assertRaises(CandleDataError):
            parse_candle_rows(json.loads(_payload([["x"] * 9])))

    def test_fetch_paginates_dedupes_and_rate_limits(self):
        pages = {
            None: [_row(5000, 105), _row(4000, 104), _row(3000, 103)],
            "3000": [_row(3000, 103), _row(2000, 102), _row(1000, 101)],
            "1000": [_row(1000, 101)],
        }
        seen_urls, sleeps = [], []

        def transport(url, timeout):
            seen_urls.append(url)
            after = urllib.parse.parse_qs(
                urllib.parse.urlparse(url).query).get("after", [None])[0]
            return 200, _payload(pages[after])

        candles = fetch_candles(pages=5, transport=transport,
                                sleep=sleeps.append)
        self.assertEqual([c.ts for c in candles],
                         [1000, 2000, 3000, 4000, 5000])
        self.assertEqual(len(seen_urls), 3)  # stops on short page
        self.assertEqual(len(sleeps), 2)     # rate limit between pages
        self.assertTrue(all("okx.com/api/v5/market/candles" in u
                            for u in seen_urls))

    def test_fetch_http_error_fail_closed(self):
        with self.assertRaises(CandleDataError):
            fetch_candles(pages=1, transport=lambda u, t: (500, "err"))

    def test_save_load_roundtrip_with_metadata(self):
        candles = [Candle(1000, 1.0, 2.0, 0.5, 1.5),
                   Candle(2000, 1.5, 2.5, 1.0, 2.0)]
        with tempfile.TemporaryDirectory() as td:
            path = save_candles(candles, "ETH-USDT-SWAP", "1H",
                                directory=td,
                                fetched_at="2026-12-25T00:00:00+00:00")
            meta, loaded = load_candles(path)
        self.assertEqual(loaded, candles)
        self.assertEqual(meta["inst_id"], "ETH-USDT-SWAP")
        self.assertIn("public", meta["source"])
        self.assertEqual(meta["count"], 2)


class StrategyBacktestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.candles = generate_sample_candles(count=500, seed=42)

    def test_compare_strategies_deterministic(self):
        first = compare_strategies(self.candles)
        second = compare_strategies(self.candles)
        self.assertEqual(first, second)
        names = [r["strategy"] for r in first]
        self.assertEqual(len(names), 7)  # 3 long + 3 long/short + ref
        self.assertTrue(any(n.startswith("ma_cross") for n in names))
        self.assertTrue(any(n.startswith("rsi") for n in names))
        self.assertTrue(any(n.startswith("breakout") for n in names))
        for row in first:
            self.assertIn("total_return_pct", row)
            self.assertIn("fees_paid", row)
            self.assertTrue(row["simulated"])

    def test_parameter_sensitivity_grid(self):
        rows = parameter_sensitivity(self.candles)
        self.assertEqual(len(rows), 11)  # 4 MA + 4 RSI + 3 breakout
        self.assertEqual(rows, parameter_sensitivity(self.candles))

    def test_rsi_enters_oversold_and_exits(self):
        # Sharp fall then recovery: RSI must trigger a round trip.
        closes = [100.0] * 20 + [100.0 - i * 2 for i in range(1, 16)] \
            + [70.0 + i * 2 for i in range(1, 21)]
        candles = [Candle(i, c, c, c, c) for i, c in enumerate(closes)]
        rows = compare_strategies(candles, qty=1.0)
        rsi_row = next(r for r in rows
                       if r["strategy"].startswith("rsi"))
        self.assertGreaterEqual(rsi_row["trades"], 1)

    def test_breakout_enters_on_channel_break(self):
        closes = [100.0] * 30 + [110.0, 112.0, 90.0]
        candles = [Candle(i, c, c, c, c) for i, c in enumerate(closes)]
        rows = compare_strategies(candles, qty=1.0)
        row = next(r for r in rows if r["strategy"].startswith("breakout"))
        self.assertGreaterEqual(row["trades"], 1)

    def test_strategy_param_validation(self):
        with self.assertRaises(ValueError):
            RsiMeanReversion(period=1)
        with self.assertRaises(ValueError):
            RsiMeanReversion(oversold=60, exit_level=55)
        with self.assertRaises(ValueError):
            Breakout(lookback=1)

    def test_backtest_report_sample_cli(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "backtest_report.py"),
             "--sample", "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(len(report["comparison"]), 7)
        self.assertEqual(len(report["sensitivity"]), 11)

    def test_backtest_report_file_cli(self):
        with tempfile.TemporaryDirectory() as td:
            path = save_candles(self.candles, "BTC-USDT-SWAP", "1H",
                                directory=td)
            proc = subprocess.run(
                [sys.executable,
                 str(ROOT / "tools" / "backtest_report.py"),
                 "--file", str(path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ma_cross", proc.stdout)
        self.assertIn("参数敏感性", proc.stdout)


if __name__ == "__main__":
    unittest.main()
