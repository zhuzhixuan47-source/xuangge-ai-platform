"""Quant research deepening tests (simulation only, offline)."""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.paper_trading import Candle, generate_sample_candles  # noqa: E402
from xg_platform.quant_research import (  # noqa: E402
    QuantResearchError, align_candles, correlation_matrix,
    equal_weights, kelly_fraction, monthly_returns, multi_timeframe,
    realized_volatility, resample_candles, risk_parity_weights,
    rolling_sharpe, run_portfolio_backtest, volatility_target_weight)


def _hourly(count: int, start: float = 100.0,
            step: float = 1.0) -> list[Candle]:
    rows = []
    price = start
    for i in range(count):
        close = price + step
        rows.append(Candle(i, price, max(price, close) + 0.5,
                           min(price, close) - 0.5, close))
        price = close
    return rows


class ResampleTests(unittest.TestCase):
    def test_resample_1h_to_4h_ohlc_aggregation(self):
        rows = _hourly(8)
        out = resample_candles(rows, "1H", "4H")
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0].ts, 0)
        self.assertEqual(out[0].open, 100.0)
        self.assertEqual(out[0].close, 104.0)
        self.assertEqual(out[0].high, 104.5)
        self.assertEqual(out[0].low, 99.5)
        self.assertEqual(out[1].open, 104.0)
        self.assertEqual(out[1].close, 108.0)

    def test_resample_drops_incomplete_tail_and_ms_buckets(self):
        rows = _hourly(10)  # 2 full 4H buckets + 2 leftover hours
        self.assertEqual(len(resample_candles(rows, "1H", "4H")), 2)
        self.assertEqual(
            len(resample_candles(rows, "1H", "4H",
                                 drop_incomplete=False)), 3)
        base = 1_767_225_600_000  # 2026-01-01T00:00Z in ms
        ms_rows = [Candle(base + i * 3_600_000, 100 + i, 101 + i,
                          99 + i, 100.5 + i) for i in range(24)]
        daily = resample_candles(ms_rows, "1H", "1D")
        self.assertEqual(len(daily), 1)
        self.assertEqual(daily[0].ts, base)
        self.assertEqual(daily[0].close, 123.5)

    def test_resample_rejects_non_multiple_and_bad_bars(self):
        rows = _hourly(48)
        with self.assertRaises(QuantResearchError):
            resample_candles(rows, "4H", "1H")
        with self.assertRaises(QuantResearchError):
            resample_candles(rows, "1H", "1H")
        with self.assertRaises(QuantResearchError):
            resample_candles(rows, "2H", "4H")
        frames = multi_timeframe(rows, "1H", ["4H", "1D"])
        self.assertEqual(len(frames["4H"]), 12)
        self.assertEqual(len(frames["1D"]), 2)

    def test_align_inner_joins_on_common_timestamps(self):
        left = _hourly(10)
        right = [c for c in _hourly(10, start=50.0) if c.ts != 3]
        aligned = align_candles({"BTC": left, "ETH": right})
        self.assertEqual(len(aligned["BTC"]), 9)
        self.assertEqual([c.ts for c in aligned["BTC"]],
                         [c.ts for c in aligned["ETH"]])
        with self.assertRaises(QuantResearchError):
            align_candles({"A": _hourly(3),
                           "B": [Candle(100 + i, 1, 1, 1, 1)
                                 for i in range(3)]})


class SizingTests(unittest.TestCase):
    def test_volatility_target_weight_formula_and_cap(self):
        self.assertAlmostEqual(
            volatility_target_weight(0.20, 0.60), 1 / 3, places=6)
        self.assertEqual(volatility_target_weight(0.20, 0.10), 1.0)
        self.assertEqual(
            volatility_target_weight(0.20, 0.10, max_weight=0.5), 0.5)
        with self.assertRaises(QuantResearchError):
            volatility_target_weight(0.20, 0.0)

    def test_kelly_fraction_formula_cap_and_negative_edge(self):
        # p=0.5, b=2 -> full Kelly 0.25; half-Kelly 0.125.
        self.assertAlmostEqual(
            kelly_fraction(0.5, 2.0, 1.0), 0.125, places=6)
        # Huge edge still capped.
        self.assertEqual(
            kelly_fraction(0.9, 10.0, 1.0, fraction=1.0, cap=0.25),
            0.25)
        # Negative edge sizes to zero, never negative.
        self.assertEqual(kelly_fraction(0.3, 1.0, 1.0), 0.0)
        with self.assertRaises(QuantResearchError):
            kelly_fraction(1.5, 1.0, 1.0)

    def test_equal_and_risk_parity_weights(self):
        self.assertEqual(equal_weights(["BTC", "ETH"]),
                         {"BTC": 0.5, "ETH": 0.5})
        weights = risk_parity_weights({"BTC": 0.6, "ETH": 0.3})
        self.assertAlmostEqual(sum(weights.values()), 1.0, places=9)
        # Lower-vol asset gets the larger weight, inverse proportion.
        self.assertAlmostEqual(weights["ETH"], 2 * weights["BTC"],
                               places=9)
        with self.assertRaises(QuantResearchError):
            risk_parity_weights({"BTC": 0.0})

    def test_realized_volatility_positive_and_ordered(self):
        calm = [100.0 + (0.1 if i % 2 else -0.1) for i in range(50)]
        wild = [100.0 + (3.0 if i % 2 else -3.0) for i in range(50)]
        self.assertGreater(realized_volatility(wild),
                           realized_volatility(calm))
        self.assertGreater(realized_volatility(calm), 0)


class PortfolioTests(unittest.TestCase):
    def _series(self, count: int = 720):
        return {
            "BTC-USDT-SWAP": generate_sample_candles(
                count=count, seed=42, start_price=50_000.0),
            "ETH-USDT-SWAP": generate_sample_candles(
                count=count, seed=49, start_price=3_000.0),
        }

    def test_equal_weight_portfolio_report_fields(self):
        result = run_portfolio_backtest(self._series())
        self.assertTrue(result["simulated"])
        self.assertIn("非实盘", result["disclaimer"])
        self.assertEqual(result["symbols"],
                         ["BTC-USDT-SWAP", "ETH-USDT-SWAP"])
        self.assertEqual(result["bars"], 720)
        self.assertEqual(len(result["points"]), 720)
        self.assertGreater(result["rebalances"], 0)
        self.assertGreater(result["fees_paid"], 0)
        self.assertFalse(result["halted"])
        self.assertEqual(set(result["asset_buy_hold_pct"]),
                         {"BTC-USDT-SWAP", "ETH-USDT-SWAP"})
        self.assertTrue(result["monthly_returns"])
        self.assertIn("month", result["monthly_returns"][0])
        self.assertEqual(
            result["correlation"]["BTC-USDT-SWAP"]["BTC-USDT-SWAP"], 1.0)
        self.assertEqual(len(result["rolling_sharpe"]), 720)
        first_weights = result["points"][0]["weights"]
        self.assertAlmostEqual(sum(first_weights.values()), 1.0, places=3)

    def test_risk_parity_and_sizing_caps_reduce_exposure(self):
        plain = run_portfolio_backtest(self._series(),
                                       weighting="risk_parity")
        capped = run_portfolio_backtest(
            self._series(), weighting="risk_parity",
            target_vol=0.05, kelly_cap=0.30)
        plain_gross = max(p["gross_exposure"] for p in plain["points"])
        capped_gross = max(p["gross_exposure"] for p in capped["points"])
        self.assertLess(capped_gross, plain_gross)
        for point in capped["points"]:
            for weight in point["weights"].values():
                self.assertLessEqual(weight, 0.3001)

    def test_drawdown_breaker_liquidates_and_halts(self):
        crashing = []
        price = 100.0
        for i in range(200):
            close = price * 0.99  # steady -1% per bar
            crashing.append(Candle(i, price, price, close, close))
            price = close
        result = run_portfolio_backtest(
            {"BTC-USDT-SWAP": crashing, "ETH-USDT-SWAP": crashing},
            drawdown_breaker_pct=10.0)
        self.assertTrue(result["halted"])
        self.assertEqual(len(result["breaker_events"]), 1)
        self.assertGreaterEqual(
            result["breaker_events"][0]["drawdown_pct"], 10.0)
        tail = result["points"][-1]
        self.assertEqual(tail["gross_exposure"], 0.0)
        # Equity frozen after the halt (cash only).
        halt_index = result["breaker_events"][0]["index"]
        self.assertEqual(result["points"][halt_index]["equity"],
                         tail["equity"])

    def test_portfolio_rejects_bad_inputs(self):
        with self.assertRaises(QuantResearchError):
            run_portfolio_backtest(self._series(), weighting="magic")
        with self.assertRaises(QuantResearchError):
            run_portfolio_backtest(self._series(), kelly_cap=2.0)
        with self.assertRaises(QuantResearchError):
            run_portfolio_backtest({})


class ReportAnalyticsTests(unittest.TestCase):
    def test_monthly_returns_grouping(self):
        base = 1_767_225_600_000  # 2026-01-01 UTC
        day = 86_400_000
        points = [
            {"ts": base, "equity": 10_000.0},
            {"ts": base + 30 * day, "equity": 11_000.0},   # Jan 31
            {"ts": base + 31 * day, "equity": 10_450.0},   # Feb 1
            {"ts": base + 58 * day, "equity": 10_450.0},   # Feb 28
        ]
        rows = monthly_returns(points)
        self.assertEqual([r["month"] for r in rows],
                         ["2026-01", "2026-02"])
        self.assertAlmostEqual(rows[0]["return_pct"], 10.0, places=4)
        self.assertAlmostEqual(rows[1]["return_pct"], -5.0, places=4)

    def test_rolling_sharpe_window_and_sign(self):
        rising = [10_000.0 * (1.001 ** i) for i in range(100)]
        rolling = rolling_sharpe(rising, window=20)
        self.assertEqual(len(rolling), 100)
        self.assertTrue(all(v is None for v in rolling[:20]))
        self.assertIsNotNone(rolling[-1])
        flat = rolling_sharpe([100.0] * 50, window=10)
        self.assertEqual(flat[-1], 0.0)
        with self.assertRaises(QuantResearchError):
            rolling_sharpe(rising, window=1)

    def test_correlation_matrix_perfect_and_inverse(self):
        closes = [100.0, 101.0, 99.0, 102.0, 103.0, 98.0]
        inverse = [200.0, 198.0, 202.0, 196.0, 194.0, 204.0]
        matrix = correlation_matrix({"A": closes, "B": closes,
                                     "C": inverse})
        self.assertEqual(matrix["A"]["B"], 1.0)
        self.assertLess(matrix["A"]["C"], -0.9)
        flat = correlation_matrix({"A": closes, "F": [50.0] * 6})
        self.assertIsNone(flat["A"]["F"])


class CliTests(unittest.TestCase):
    def _run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "quant_research.py"),
             *args],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120)

    def test_cli_portfolio_sample_json(self):
        proc = self._run("portfolio", "--sample",
                         "--weighting", "risk_parity",
                         "--breaker", "15", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["simulated"])
        self.assertIn("非实盘", payload["disclaimer"])
        self.assertEqual(payload["weighting"], "risk_parity")
        self.assertTrue(payload["monthly_returns"])
        self.assertIn("correlation", payload)

    def test_cli_resample_and_sizing_text(self):
        proc = self._run("resample", "--sample", "--to", "4H,1D")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("4H:", proc.stdout)
        self.assertIn("非实盘", proc.stdout)
        proc = self._run("sizing", "--target-vol", "0.2",
                         "--realized-vol", "0.6", "--win-rate", "0.45",
                         "--avg-win", "2", "--avg-loss", "1")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("波动率目标仓位", proc.stdout)
        self.assertIn("凯利上限", proc.stdout)

    def test_cli_rejects_bad_weighting_inputs(self):
        proc = self._run("sizing", "--target-vol", "0.2",
                         "--realized-vol", "0", "--win-rate", "0.45",
                         "--avg-win", "2", "--avg-loss", "1")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("拒绝执行", proc.stderr)


if __name__ == "__main__":
    unittest.main()
