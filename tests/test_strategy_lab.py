"""Strategy lab tests: grid/OOS, replay persistence, scorecard/risk."""
from __future__ import annotations

import importlib.util
import json
import math
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.paper_trading import (  # noqa: E402
    Candle, generate_sample_candles, run_backtest)
from xg_platform.strategy_lab import (  # noqa: E402
    PaperReplaySession, StrategyLabError, StrategySpec, build_risk_report,
    build_scorecard, collect_replay, replay_strategy, run_grid_search,
    save_replay_result)


def _load_dashboard():
    spec = importlib.util.spec_from_file_location(
        "dashboard_strategy_lab", ROOT / "tools" / "dashboard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _trend_candles(count=240, *, start=100.0, step=0.35):
    candles = []
    price = start
    for i in range(count):
        # Alternating waves create repeatable crosses without randomness.
        close = price + step + math.sin(i / 7.0) * 1.8
        candles.append(Candle(
            1_700_000_000_000 + i * 3_600_000,
            price, max(price, close) + 0.4,
            min(price, close) - 0.4, close))
        price = close
    return candles


class ReplayTests(unittest.TestCase):
    def test_step_by_step_replay_records_position_and_equity(self):
        candles = _trend_candles(160)
        spec = StrategySpec("ma_cross", {"fast": 3, "slow": 10},
                            direction="both", qty=0.05)
        session = PaperReplaySession(spec, candles)
        first = session.step()
        self.assertEqual(first["index"], 0)
        self.assertEqual(first["position_side"], "flat")
        seen = [first]
        while not session.done:
            seen.append(session.step())
        result = session.result()
        self.assertEqual(len(seen), len(candles))
        self.assertEqual(len(result["points"]), len(candles))
        self.assertTrue(any(p["position_qty"] != 0
                            for p in result["points"]))
        self.assertEqual(result["points"][-1]["position_qty"], 0)
        self.assertTrue(result["simulated"])
        self.assertIn("非投资建议", result["disclaimer"])

    def test_replay_matches_existing_backtest_summary(self):
        candles = generate_sample_candles(count=220, seed=11)
        spec = StrategySpec("ma_cross", {"fast": 5, "slow": 20})
        replay = replay_strategy(spec, candles)
        legacy = run_backtest(spec.create(), candles)
        self.assertEqual(replay["scorecard"]["final_equity"],
                         legacy["final_equity"])
        self.assertEqual(replay["scorecard"]["total_return_pct"],
                         legacy["total_return_pct"])
        self.assertEqual(replay["scorecard"]["trades"], legacy["trades"])
        self.assertEqual(replay["scorecard"]["fees_paid"],
                         legacy["fees_paid"])

    def test_warmup_updates_indicators_without_trading(self):
        candles = _trend_candles(180)
        spec = StrategySpec("breakout", {"lookback": 20,
                                         "exit_lookback": 10},
                            qty=0.05)
        warmed = replay_strategy(spec, candles[100:],
                                 warmup_candles=candles[:100])
        cold = replay_strategy(spec, candles[100:])
        self.assertEqual(warmed["warmup_candles"], 100)
        self.assertEqual(len(warmed["points"]), 80)
        # Warmup is observable in early indicator readiness: warmed
        # replay can signal in its first bars, cold breakout cannot
        # until it has collected lookback highs/lows.
        self.assertTrue(any(p["signal"] for p in warmed["points"][:20]))
        self.assertFalse(any(p["signal"] for p in cold["points"][:20]))
        with self.assertRaises(StrategyLabError):
            replay_strategy(spec, candles[100:],
                            warmup_candles=candles[90:110])

    def test_replay_persistence_and_collect(self):
        result = replay_strategy(
            StrategySpec("ma_cross", {"fast": 3, "slow": 10}, qty=0.05),
            _trend_candles(140))
        with tempfile.TemporaryDirectory() as tmp:
            run_id = save_replay_result(
                result, data_dir=tmp, run_id="unit-replay",
                created_at="2026-12-26T00:00:00+00:00")
            self.assertEqual(run_id, "unit-replay")
            db_path = Path(tmp) / "paper_replay.sqlite3"
            with closing(sqlite3.connect(db_path)) as db:
                count = db.execute(
                    "SELECT COUNT(*) FROM paper_replay_points "
                    "WHERE run_id=?", (run_id,)).fetchone()[0]
            self.assertEqual(count, 140)
            collected = collect_replay(tmp, max_points=20)
            self.assertTrue(collected["available"])
            self.assertEqual(collected["latest"]["run_id"], run_id)
            self.assertLessEqual(len(collected["points"]), 21)
            self.assertEqual(collected["points"][-1]["idx"], 139)
            self.assertEqual(
                collected["latest"]["summary"]["scorecard"]["score"],
                result["scorecard"]["score"])

    def test_collect_replay_degrades_on_corrupt_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "paper_replay.sqlite3").write_bytes(b"not sqlite")
            collected = collect_replay(tmp)
            self.assertFalse(collected["available"])
            self.assertIsNotNone(collected["error"])


class ScorecardRiskTests(unittest.TestCase):
    def test_scorecard_metrics_and_components(self):
        points = [
            {"equity": 10_100.0, "position_qty": 0.1},
            {"equity": 9_900.0, "position_qty": 0.1},
            {"equity": 10_300.0, "position_qty": 0.0},
            {"equity": 10_200.0, "position_qty": 0.0},
        ]
        card = build_scorecard(
            points, initial_cash=10_000.0,
            closed_trade_pnls=[300.0, -100.0, 100.0, -50.0, 25.0],
            fees_paid=12.5, turnover_notional=25_000.0,
            periods_per_year=365)
        self.assertEqual(card["total_return_pct"], 2.0)
        self.assertAlmostEqual(card["max_drawdown_pct"], 1.9802, places=3)
        self.assertEqual(card["win_rate_pct"], 60.0)
        self.assertEqual(card["turnover_ratio"], 2.5)
        self.assertEqual(card["profit_factor"], 2.8333)
        self.assertTrue(math.isfinite(card["sharpe"]))
        component_total = sum(
            v for k, v in card["score_components"].items()
            if isinstance(v, (int, float)))
        self.assertAlmostEqual(component_total, card["score"], delta=0.05)

    def test_risk_report_drawdown_streak_and_only_reduces_size(self):
        points = [
            {"index": 0, "ts": 1, "equity": 10_500.0,
             "position_qty": 0.1, "position_side": "long",
             "unrealized_pnl": 500.0, "realized_pnl": 0.0,
             "fees_paid": 5.0},
            {"index": 1, "ts": 2, "equity": 9_000.0,
             "position_qty": 0.1, "position_side": "long",
             "unrealized_pnl": -900.0, "realized_pnl": -500.0,
             "fees_paid": 15.0},
            {"index": 2, "ts": 3, "equity": 10_600.0,
             "position_qty": 0.0, "position_side": "flat",
             "unrealized_pnl": 0.0, "realized_pnl": 650.0,
             "fees_paid": 20.0},
        ]
        card = build_scorecard(
            points, initial_cash=10_000.0,
            closed_trade_pnls=[-100, -90, -80, -70, -60, 500],
            fees_paid=20, turnover_notional=30_000)
        report = build_risk_report(
            points, scorecard=card,
            closed_trade_pnls=[-100, -90, -80, -70, -60, 500],
            current_qty=0.2, leverage=10, last_close=50_000,
            target_max_drawdown_pct=10)
        dd = report["max_drawdown"]
        self.assertEqual(dd["peak_index"], 0)
        self.assertEqual(dd["trough_index"], 1)
        self.assertEqual(dd["recovery_index"], 2)
        self.assertTrue(dd["recovered"])
        self.assertEqual(report["losing_streak"]
                         ["max_consecutive_losses"], 5)
        suggestion = report["position_suggestion"]
        self.assertLess(suggestion["suggested_qty"], 0.2)
        self.assertTrue(suggestion["never_increases_position"])
        self.assertIn("不构成投资建议", suggestion["scope"])


class GridSearchTests(unittest.TestCase):
    def test_grid_search_in_out_split_and_overfit_fields(self):
        candles = generate_sample_candles(count=360, seed=42)
        result = run_grid_search(
            candles, family="ma_cross",
            grid={"fast": [3, 5, 8], "slow": [10, 20, 30]},
            direction="both", qty=0.05)
        self.assertEqual(result["candidate_count"], 9)
        self.assertEqual(result["split"]["train_candles"], 252)
        self.assertEqual(result["split"]["test_candles"], 108)
        self.assertEqual(
            result["best_in_sample"]["in_sample_rank"], 1)
        self.assertIn("out_of_sample_rank", result["best_in_sample"])
        self.assertIn("overfit", result["best_in_sample"])
        self.assertIn("warning", result["overfit_summary"])
        for row in result["candidates"]:
            self.assertIn("sharpe", row["out_of_sample"])
            self.assertIn("turnover_ratio", row["out_of_sample"])
            self.assertIn(row["overfit"]["level"], ("低", "中", "高"))

    def test_grid_rejects_unbounded_or_invalid_inputs(self):
        candles = generate_sample_candles(count=100, seed=1)
        with self.assertRaises(StrategyLabError):
            run_grid_search(candles, grid={"fast": list(range(1, 30))})
        with self.assertRaises(StrategyLabError):
            run_grid_search(candles, grid={"unknown": [1]})
        with self.assertRaises(StrategyLabError):
            run_grid_search(candles, train_ratio=0.95)
        with self.assertRaises(StrategyLabError):
            StrategySpec("ma_cross", {"fast": 20, "slow": 5}).create()
        with self.assertRaises(StrategyLabError):
            replay_strategy(StrategySpec("ma_cross"),
                            list(reversed(_trend_candles(20))))

    def test_all_strategy_families_grid(self):
        candles = generate_sample_candles(count=300, seed=5)
        for family, grid in (
                ("rsi_reversion", {"period": [7, 14],
                                   "oversold": [25, 30]}),
                ("breakout", {"lookback": [10, 20],
                              "exit_lookback": [5, 10]})):
            with self.subTest(family=family):
                result = run_grid_search(
                    candles, family=family, grid=grid, qty=0.05)
                self.assertEqual(result["candidate_count"], 4)


class CliDashboardTests(unittest.TestCase):
    def test_cli_grid_replay_risk_and_dashboard_section(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            grid = subprocess.run(
                [sys.executable, str(ROOT / "tools" / "strategy_lab.py"),
                 "grid", "--sample", "--candles", "240",
                 "--grid-json", '{"fast":[3,5],"slow":[10,20]}',
                 "--json"],
                cwd=ROOT, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=60)
            self.assertEqual(grid.returncode, 0, grid.stderr)
            payload = json.loads(grid.stdout)
            self.assertEqual(payload["candidate_count"], 4)
            self.assertTrue(payload["simulated"])

            replay = subprocess.run(
                [sys.executable, str(ROOT / "tools" / "strategy_lab.py"),
                 "replay", "--sample", "--candles", "160", "--save",
                 "--data-dir", str(data_dir), "--run-id", "cli-replay"],
                cwd=ROOT, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=60)
            self.assertEqual(replay.returncode, 0, replay.stderr)
            self.assertIn("已落表", replay.stdout)
            self.assertIn("非投资建议", replay.stdout)

            risk = subprocess.run(
                [sys.executable, str(ROOT / "tools" / "strategy_lab.py"),
                 "risk", "--sample", "--candles", "160",
                 "--strategy", "breakout"],
                cwd=ROOT, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=60)
            self.assertEqual(risk.returncode, 0, risk.stderr)
            self.assertIn("最大回撤归因", risk.stdout)
            self.assertIn("仓位建议（仅模拟）", risk.stdout)

            dashboard = _load_dashboard()
            page = dashboard.render_html(
                dashboard.collect_dashboard(data_dir))
            self.assertIn("策略实验室与模拟回放", page)
            self.assertIn("cli-replay", page)
            self.assertIn("模拟回放权益曲线", page)
            self.assertIn("只降不升", page)

    def test_strategy_lab_has_no_network_or_real_order_path(self):
        source = (ROOT / "src/xg_platform/strategy_lab.py").read_text(
            encoding="utf-8")
        for forbidden in ("urllib", "requests", "socket", "okx_readonly",
                          "place_order_real", "OKX_API"):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()
