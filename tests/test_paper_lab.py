"""v0.9 paper lab: replay dashboard, robustness scan, breaker drill."""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.paper_lab import (  # noqa: E402
    PaperLabError, ReplayDashboardSession, build_replay_dashboard,
    run_circuit_breaker_drill, run_robustness_scan)
from xg_platform.paper_trading import (  # noqa: E402
    Candle, RiskLimits, generate_sample_candles)
from xg_platform.strategy_lab import StrategySpec, replay_strategy  # noqa: E402


def _candles(count=300, seed=42):
    return generate_sample_candles(count=count, seed=seed)


def _trend_candles(count=240, *, start=100.0, step=0.2):
    # Flat first so the fast/slow diff starts at zero and the trend
    # onset is a genuine cross (a pure ramp never crosses).
    rows = []
    price = start
    for i in range(count):
        close = price + (0.0 if i < 60 else step)
        rows.append(Candle(i, price, max(price, close) + 0.05,
                           min(price, close) - 0.05, close))
        price = close
    return rows


class ReplayDashboardTests(unittest.TestCase):
    def test_playback_controls_and_seek_exactness(self):
        spec = StrategySpec(family="ma_cross")
        dash = ReplayDashboardSession(spec, _candles(200), frame_every=10)
        snap = dash.snapshot()
        self.assertEqual(snap["playback"]["index"], 0)
        self.assertEqual(snap["position_side"], "flat")
        self.assertTrue(snap["simulated"] and snap["offline"])
        # tick does nothing while paused; play + speed drives advance.
        self.assertEqual(dash.tick()["playback"]["index"], 0)
        dash.play()
        dash.set_speed(2.0)
        self.assertEqual(dash.tick()["playback"]["index"], 20)
        dash.pause()
        self.assertEqual(dash.tick()["playback"]["index"], 20)
        self.assertEqual(dash.step_once()["playback"]["index"], 21)
        # Seek backwards rebuilds deterministically: same equity as a
        # fresh session advanced to the same index.
        back = dash.seek(50)
        fresh = ReplayDashboardSession(spec, _candles(200), frame_every=10)
        expected = fresh.advance(50)
        self.assertEqual(back["equity"], expected["equity"])
        self.assertEqual(back["current"], expected["current"])
        self.assertEqual(dash.seek(0)["playback"]["progress_pct"], 0.0)
        with self.assertRaises(PaperLabError):
            dash.seek(201)
        with self.assertRaises(PaperLabError):
            dash.set_speed(3.0)
        with self.assertRaises(PaperLabError):
            dash.advance(0)

    def test_finish_matches_plain_replay(self):
        spec = StrategySpec(family="breakout")
        candles = _candles(300, seed=7)
        dash = ReplayDashboardSession(spec, candles, frame_every=25)
        dash.advance(40)
        finished = dash.finish()
        plain = replay_strategy(spec, candles)
        self.assertEqual(finished["result"]["scorecard"],
                         plain["scorecard"])
        snap = finished["snapshot"]
        self.assertTrue(snap["playback"]["done"])
        self.assertFalse(snap["playback"]["playing"])
        self.assertEqual(snap["equity"],
                         plain["scorecard"]["final_equity"])
        self.assertTrue(snap["equity_sparkline"])
        self.assertLessEqual(len(snap["equity_sparkline"]), 60)
        self.assertLessEqual(len(snap["recent_points"]), 5)

    def test_build_dashboard_frames_bounded_and_alerts(self):
        spec = StrategySpec(family="ma_cross")
        result = build_replay_dashboard(
            spec, _candles(500), frame_every=1, max_frames=20)
        self.assertLessEqual(result["frame_count"], 20)
        self.assertEqual(result["frame_every"], 25)
        self.assertEqual(result["frames"][-1]["playback"]["index"], 500)
        self.assertEqual(result["mode"], "offline_deterministic_playback")
        for frame in result["frames"]:
            self.assertNotIn("equity_sparkline", frame)
        for row in result["alert_timeline"]:
            self.assertGreaterEqual(row["frames"], 1)
            self.assertGreaterEqual(row["first_index"], 1)

    def test_dashboard_alerts_drawdown_and_circuit(self):
        # Steady decline with a long-biased MA spec and a tight daily
        # limit: drawdown + daily-loss alerts must surface in frames.
        rows = []
        price = 100.0
        for i in range(160):
            factor = 1.0 if i < 40 else 1.004 if i < 80 else 0.97
            close = price * factor
            rows.append(Candle(i, price, max(price, close) + 0.05,
                               min(price, close) - 0.05, close))
            price = close
        spec = StrategySpec(family="ma_cross", qty=50.0)
        result = build_replay_dashboard(
            spec, rows, frame_every=5, drawdown_warn_pct=1.0,
            limits=RiskLimits(max_daily_loss=50.0,
                              max_order_notional=100_000.0,
                              max_total_notional=100_000.0))
        codes = {row["code"] for row in result["alert_timeline"]}
        self.assertIn("drawdown", codes)
        self.assertTrue(
            codes & {"daily_loss_near_limit", "circuit_open"},
            f"expected daily-loss alert, got {codes}")

    def test_dashboard_validation(self):
        spec = StrategySpec(family="ma_cross")
        with self.assertRaises(PaperLabError):
            ReplayDashboardSession(spec, _candles(50), frame_every=0)
        with self.assertRaises(PaperLabError):
            build_replay_dashboard(spec, _candles(50), max_frames=201)
        with self.assertRaises(PaperLabError):
            ReplayDashboardSession(spec, _candles(50),
                                   daily_loss_warn_ratio=1.5)


class RobustnessScanTests(unittest.TestCase):
    def test_scan_structure_and_dedup(self):
        spec = StrategySpec(family="ma_cross")
        result = run_robustness_scan(spec, _candles(300))
        self.assertTrue(result["simulated"] and result["offline"])
        summary = result["summary"]
        self.assertIn(summary["verdict"],
                      ("robust", "watch", "fragile", "insufficient"))
        # fast=5: -20%/-10% both round to 4, +10%/+20% both to 6, so
        # duplicates are skipped, not double-counted.
        self.assertGreaterEqual(summary["skipped_neighbours"], 2)
        ok_values = [(r["param"], r["value"]) for r in result["neighbours"]
                     if r["status"] == "ok"
                     and r["dimension"] == "parameter"]
        self.assertEqual(len(ok_values), len(set(ok_values)))
        cost = [r for r in result["neighbours"]
                if r["dimension"] == "cost_stress"]
        self.assertEqual([r["value"] for r in cost], [2.0, 3.0])
        # Higher cost stress can never improve the same strategy.
        self.assertLessEqual(cost[1]["metrics"]["total_return_pct"],
                             cost[0]["metrics"]["total_return_pct"] + 1e-9)
        self.assertEqual({p["param"] for p in result["per_param"]},
                         {"fast", "slow"})
        self.assertIn(summary["most_sensitive_param"], ("fast", "slow"))
        self.assertLessEqual(summary["return_q1_pct"],
                             summary["return_q3_pct"])

    def test_scan_invalid_neighbours_reported(self):
        # fast=19, slow=20: +20% fast -> 23 >= slow is invalid and
        # must be reported, not clamped or dropped.
        spec = StrategySpec(family="ma_cross",
                            params={"fast": 19, "slow": 20})
        result = run_robustness_scan(spec, _candles(200),
                                     perturbations=(0.2,),
                                     cost_multipliers=())
        invalid = [r for r in result["neighbours"]
                   if r["status"] == "invalid"]
        self.assertTrue(invalid)
        self.assertTrue(all(r["reason"] for r in invalid))
        self.assertEqual(result["summary"]["invalid_neighbours"],
                         len(invalid))

    def test_scan_trend_plateau_not_spike_flagged(self):
        spec = StrategySpec(family="ma_cross", qty=1.0)
        result = run_robustness_scan(spec, _trend_candles(),
                                     cost_multipliers=(2.0,))
        self.assertGreater(result["base_metrics"]["total_return_pct"], 0)
        self.assertGreaterEqual(result["summary"]["profitable_pct"], 50)
        self.assertNotIn("基准盈利但邻域收益中位数非正，疑似参数尖峰",
                         result["summary"]["flags"])

    def test_scan_validation_and_work_budget(self):
        spec = StrategySpec(family="ma_cross")
        with self.assertRaises(PaperLabError):
            run_robustness_scan(spec, _candles(100), perturbations=(0.0,))
        with self.assertRaises(PaperLabError):
            run_robustness_scan(spec, _candles(100),
                                perturbations=tuple([0.1] * 9))
        with self.assertRaises(PaperLabError):
            run_robustness_scan(spec, _candles(100),
                                cost_multipliers=(0.5,))
        with self.assertRaises(PaperLabError):
            run_robustness_scan(spec, _candles(20))  # below minimum
        # Work budget: many candles x many neighbours is refused
        # before running (R4-style input bound).
        with self.assertRaises(PaperLabError):
            run_robustness_scan(
                spec, _candles(100_000),
                perturbations=(-0.4, -0.3, -0.2, -0.1,
                               0.1, 0.2, 0.3, 0.4))


class CircuitBreakerDrillTests(unittest.TestCase):
    def test_drill_all_scenarios_pass(self):
        result = run_circuit_breaker_drill()
        self.assertEqual(result["verdict"], "PASS")
        self.assertEqual(result["passed"], result["total"])
        names = [s["name"] for s in result["scenarios"]]
        self.assertEqual(names, ["daily_loss_circuit", "kill_switch",
                                 "pending_order_blocked", "next_day_reset",
                                 "liquidation_guard"])
        for scenario in result["scenarios"]:
            self.assertTrue(all(scenario["checks"].values()), scenario)
        daily = result["scenarios"][0]["evidence"]
        self.assertGreaterEqual(daily["daily_loss_at_trigger"],
                                daily["daily_loss_limit"])
        self.assertFalse(daily["liquidated_first"])
        self.assertIn("circuit breaker", daily["opening_rejection"])

    def test_drill_liquidation_first_fails_honestly(self):
        # Leverage 20 with a large daily limit: liquidation distance
        # (~4.5%) is reached long before a 5000 daily loss, so the
        # daily-loss scenario must FAIL rather than be tuned away.
        result = run_circuit_breaker_drill(
            max_daily_loss=5_000.0, qty=50.0, leverage=20.0)
        daily = result["scenarios"][0]
        self.assertEqual(daily["verdict"], "FAIL")
        self.assertTrue(daily["evidence"]["liquidated_first"])
        self.assertEqual(result["verdict"], "FAIL")

    def test_drill_validation(self):
        with self.assertRaises(PaperLabError):
            run_circuit_breaker_drill(max_daily_loss=20_000.0)
        with self.assertRaises(PaperLabError):
            run_circuit_breaker_drill(leverage=50.0)
        with self.assertRaises(PaperLabError):
            run_circuit_breaker_drill(qty=10_000.0)  # margin > cash
        with self.assertRaises(PaperLabError):
            run_circuit_breaker_drill(entry_price=float("nan"))

    def test_drill_deterministic(self):
        self.assertEqual(run_circuit_breaker_drill(),
                         run_circuit_breaker_drill())


class PaperLabCliTests(unittest.TestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "strategy_lab.py"),
             *args], capture_output=True, text=True, encoding="utf-8",
            cwd=str(ROOT), timeout=120)

    def test_cli_dashboard_and_robustness(self):
        proc = self._run("dashboard", "--sample", "--candles", "200",
                         "--frame-every", "25")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("回放仪表", proc.stdout)
        self.assertIn("权益曲线", proc.stdout)
        proc = self._run("robustness", "--sample", "--candles", "200",
                         "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertIn(payload["summary"]["verdict"],
                      ("robust", "watch", "fragile", "insufficient"))
        self.assertTrue(payload["simulated"])

    def test_cli_drill_pass_and_reject(self):
        proc = self._run("drill")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("结论: PASS", proc.stdout)
        proc = self._run("drill", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["verdict"], "PASS")
        # Honest FAIL exits 1; invalid parameters exit 2.
        proc = self._run("drill", "--max-daily-loss", "5000",
                         "--leverage", "20")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        proc = self._run("drill", "--leverage", "50")
        self.assertEqual(proc.returncode, 2)
        proc = self._run("robustness", "--sample", "--candles", "200",
                         "--perturbations", "abc")
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
