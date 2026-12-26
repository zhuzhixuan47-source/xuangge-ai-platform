"""Strategy combo / risk budget / decay tests (simulation, offline)."""
from __future__ import annotations

import json
import math
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.paper_trading import Candle, generate_sample_candles  # noqa: E402
from xg_platform.quant_research import (  # noqa: E402
    QuantResearchError, detect_strategy_decay, risk_budget_report,
    run_strategy_combo_backtest)


def _series(closes: list[float]) -> list[Candle]:
    return [Candle(i, c, c * 1.001, c * 0.999, c)
            for i, c in enumerate(closes)]


class ComboTests(unittest.TestCase):
    def test_combo_report_fields_and_weight_bounds(self):
        result = run_strategy_combo_backtest(
            generate_sample_candles(count=720, seed=42))
        self.assertTrue(result["simulated"])
        self.assertIn("非实盘", result["disclaimer"])
        self.assertEqual(result["weights"],
                         {"trend": 0.6, "mean_reversion": 0.4,
                          "cash": 0.0})
        self.assertEqual(len(result["points"]), 720)
        self.assertLessEqual(result["max_gross_exposure"], 1.0)
        self.assertGreater(result["fees_paid"], 0)
        self.assertIn("trend", result["sleeve_contribution_pct_points"])
        self.assertIn(result["decay"]["status"],
                      ("healthy", "watch", "decayed",
                       "insufficient_data"))
        for point in result["points"]:
            self.assertLessEqual(abs(point["trend_exposure"]), 0.6)
            self.assertLessEqual(
                abs(point["mean_reversion_exposure"]), 0.4)

    def test_trend_sleeve_waits_for_complete_higher_tf_bucket(self):
        # Steady uptrend: 4H trend needs `slow` complete buckets, so
        # trend exposure stays flat early and turns long only after
        # bucket closes are known (no repainting).
        closes = [100.0 * (1.002 ** i) for i in range(200)]
        result = run_strategy_combo_backtest(
            _series(closes), trend_weight=1.0,
            mean_reversion_weight=0.0, trend_fast=2, trend_slow=4)
        early = result["points"][:16]
        self.assertTrue(all(p["trend_exposure"] == 0.0 for p in early))
        self.assertEqual(result["points"][-1]["trend_exposure"], 1.0)
        self.assertGreater(result["total_return_pct"], 0)

    def test_mean_reversion_fades_spike_and_cash_remainder(self):
        closes = [100.0 + math.sin(i / 5.0) for i in range(120)]
        closes.append(115.0)  # spike far above the rolling mean
        closes.extend([100.0] * 30)
        result = run_strategy_combo_backtest(
            _series(closes), trend_weight=0.0,
            mean_reversion_weight=0.5)
        self.assertEqual(result["weights"]["cash"], 0.5)
        spike = result["points"][120]
        self.assertLess(spike["mean_reversion_exposure"], 0)
        self.assertLessEqual(result["max_gross_exposure"], 0.5)

    def test_combo_rejects_bad_weights_and_bars(self):
        candles = generate_sample_candles(count=100, seed=1)
        with self.assertRaises(QuantResearchError):
            run_strategy_combo_backtest(
                candles, trend_weight=0.8, mean_reversion_weight=0.4)
        with self.assertRaises(QuantResearchError):
            run_strategy_combo_backtest(
                candles, trend_weight=0.0, mean_reversion_weight=0.0)
        with self.assertRaises(QuantResearchError):
            run_strategy_combo_backtest(
                candles, source_bar="4H", trend_bar="1H")
        with self.assertRaises(QuantResearchError):
            run_strategy_combo_backtest(
                candles, trend_fast=8, trend_slow=8)
        with self.assertRaises(QuantResearchError):
            run_strategy_combo_backtest(candles[:10])


class RiskBudgetTests(unittest.TestCase):
    def test_risk_budget_reduces_only_and_splits_budgets(self):
        result = risk_budget_report(
            10_000.0,
            [{"name": "trend", "weight": 0.6, "volatility": 0.5},
             {"name": "meanrev", "weight": 0.4, "volatility": 0.3}],
            target_vol=0.2)
        self.assertTrue(result["simulated"])
        self.assertIn("非实盘", result["disclaimer"])
        self.assertEqual(result["status"], "reduce_recommended")
        self.assertLess(result["suggested_scale"], 1.0)
        self.assertIn("single_weight_above_cap", result["warnings"])
        self.assertIn("portfolio_vol_above_target", result["warnings"])
        trend, meanrev = result["sleeves"]
        self.assertGreater(trend["risk_contribution_pct"],
                           meanrev["risk_contribution_pct"])
        self.assertAlmostEqual(
            trend["daily_loss_budget"] + meanrev["daily_loss_budget"],
            result["daily_loss_budget"], places=3)
        for sleeve in result["sleeves"]:
            self.assertLessEqual(abs(sleeve["suggested_weight"]),
                                 abs(sleeve["weight"]))

    def test_risk_budget_within_budget_never_scales_up(self):
        result = risk_budget_report(
            10_000.0,
            [{"name": "trend", "weight": 0.2, "volatility": 0.3}],
            target_vol=0.5)
        self.assertEqual(result["status"], "within_budget")
        self.assertEqual(result["suggested_scale"], 1.0)
        self.assertEqual(result["sleeves"][0]["suggested_weight"], 0.2)
        self.assertAlmostEqual(result["cash_weight"], 0.8)

    def test_risk_budget_short_sleeve_and_validation(self):
        result = risk_budget_report(
            10_000.0,
            [{"name": "long", "weight": 0.3, "volatility": 0.4},
             {"name": "hedge", "weight": -0.2, "volatility": 0.4}])
        self.assertAlmostEqual(result["gross_exposure"], 0.5)
        self.assertAlmostEqual(result["net_exposure"], 0.1)
        with self.assertRaises(QuantResearchError):
            risk_budget_report(0, [{"name": "a", "weight": 0.1,
                                    "volatility": 0.3}])
        with self.assertRaises(QuantResearchError):
            risk_budget_report(10_000.0, [])
        with self.assertRaises(QuantResearchError):
            risk_budget_report(
                10_000.0,
                [{"name": "a", "weight": 0.1, "volatility": 0.3},
                 {"name": "a", "weight": 0.1, "volatility": 0.3}])
        with self.assertRaises(QuantResearchError):
            risk_budget_report(
                10_000.0,
                [{"name": "a", "weight": 1.5, "volatility": 0.3}])


class DecayTests(unittest.TestCase):
    def _decaying_equities(self) -> list[float]:
        equities = [10_000.0]
        for i in range(200):  # healthy baseline, noisy uptrend
            step = 0.004 if i % 3 else -0.001
            equities.append(equities[-1] * math.exp(step))
        for i in range(200):  # decayed regime, noisy downtrend
            step = -0.004 if i % 3 else 0.001
            equities.append(equities[-1] * math.exp(step))
        return equities

    def test_decay_detected_with_alerts(self):
        result = detect_strategy_decay(
            self._decaying_equities(), window=100)
        self.assertTrue(result["simulated"])
        self.assertEqual(result["status"], "decayed")
        codes = {a["code"] for a in result["alerts"]}
        self.assertIn("mean_return_decay", codes)
        self.assertIn("recent_negative_return", codes)
        self.assertEqual(
            result["recommendation"],
            "pause_and_review_simulated_strategy")
        self.assertGreater(result["baseline"]["return_pct"], 0)
        self.assertLess(result["recent"]["return_pct"], 0)

    def test_healthy_curve_no_alerts(self):
        equities = [10_000.0]
        for i in range(400):
            step = 0.003 if i % 3 else -0.001
            equities.append(equities[-1] * math.exp(step))
        result = detect_strategy_decay(equities, window=100)
        self.assertEqual(result["status"], "healthy")
        self.assertEqual(result["alerts"], [])

    def test_insufficient_data_and_validation(self):
        result = detect_strategy_decay([100.0] * 50, window=100)
        self.assertEqual(result["status"], "insufficient_data")
        self.assertEqual(result["alerts"], [])
        with self.assertRaises(QuantResearchError):
            detect_strategy_decay([100.0, -1.0] * 200, window=10)
        with self.assertRaises(QuantResearchError):
            detect_strategy_decay([100.0] * 300, window=2)


class CliTests(unittest.TestCase):
    def _run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "quant_research.py"),
             *args],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120)

    def test_cli_combo_sample_json(self):
        proc = self._run("combo", "--sample", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["simulated"])
        self.assertIn("非实盘", payload["disclaimer"])
        self.assertIn("sleeve_contribution_pct_points", payload)
        self.assertIn("decay", payload)
        self.assertNotIn("points", payload)

    def test_cli_risk_budget_and_decay_text(self):
        proc = self._run(
            "risk-budget", "--equity", "10000",
            "--allocations", "trend:0.6:0.5,meanrev:0.4:0.3",
            "--target-vol", "0.2")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("风险预算", proc.stdout)
        self.assertIn("只降不升", proc.stdout)
        proc = self._run("decay", "--sample", "--window", "100")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("失效检测", proc.stdout)
        self.assertIn("非实盘", proc.stdout)

    def test_cli_rejects_bad_combo_weights(self):
        proc = self._run("combo", "--sample", "--trend-weight", "0.9",
                         "--mr-weight", "0.9")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("拒绝执行", proc.stderr)
        proc = self._run("risk-budget", "--equity", "10000",
                         "--allocations", "broken-format")
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
