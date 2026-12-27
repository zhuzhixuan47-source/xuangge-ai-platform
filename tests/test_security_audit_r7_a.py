"""R7 security audit, lane A: paper/strategy lab hardening.

Covers quadratic-DoS fixes (incremental audit/snapshot, sliding
windows), --candles pre-validation, terminal injection fences,
RiskLimits/magnitude/overflow guards, robustness None rendering,
malformed candle files, and the low-severity batch (symbol
pre-validation, drill cap disclosure, pre_final_close labelling,
seek no-progress, tuple candles, params deep copy, type
normalization, non-profitable-base verdict cap).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform import paper_lab  # noqa: E402
from xg_platform.candle_data import (  # noqa: E402
    CandleDataError, load_candles, parse_candle_rows, save_candles)
from xg_platform.paper_lab import (  # noqa: E402
    PaperLabError, ReplayDashboardSession, build_replay_dashboard,
    run_circuit_breaker_drill, run_robustness_scan)
from xg_platform.paper_trading import (  # noqa: E402
    Candle, MovingAverageCross, PaperAccount, PaperTradingError,
    RiskLimits, generate_sample_candles, run_backtest)
from xg_platform.strategies import Breakout, RsiMeanReversion  # noqa: E402
from xg_platform.strategy_lab import (  # noqa: E402
    StrategyLabError, StrategySpec, replay_strategy, run_grid_search,
    save_replay_result)

ESC = "\x1b"
BIDI = "\u202e"
ZW = "\u200b"


def _cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(ROOT / "tools" / "strategy_lab.py"), *args],
        capture_output=True, text=True, encoding="utf-8",
        cwd=str(ROOT), timeout=120)


def _trend(count=240, *, start=100.0, step=0.2):
    rows, price = [], start
    for i in range(count):
        close = price + (0.0 if i < 60 else step)
        rows.append(Candle(i, price, max(price, close) + 0.05,
                           min(price, close) - 0.05, close))
        price = close
    return rows


class QuadraticDosTests(unittest.TestCase):
    """M1: large windows / large inputs stay near-linear."""

    @classmethod
    def setUpClass(cls):
        cls.candles = generate_sample_candles(count=60_000)

    def test_large_window_replay_not_quadratic(self):
        for spec in (
                StrategySpec("ma_cross",
                             {"fast": 15_000, "slow": 30_000}),
                StrategySpec("breakout",
                             {"lookback": 30_000,
                              "exit_lookback": 15_000})):
            start = time.time()
            result = replay_strategy(spec, self.candles)
            elapsed = time.time() - start
            self.assertEqual(result["candles"], 60_000)
            # Slice-scanning windows would take minutes here.
            self.assertLess(elapsed, 20.0, spec.family)

    def test_snapshot_incremental_stats_match_brute_force(self):
        dash = ReplayDashboardSession(
            StrategySpec("ma_cross"), _trend(300), frame_every=10)
        dash.advance(120)
        snap = dash.snapshot()
        points = dash._session.points
        self.assertEqual(snap["fills"],
                         sum(p["fills"] for p in points))
        self.assertEqual(
            snap["peak_equity"],
            round(max([dash.initial_cash]
                      + [p["equity"] for p in points]), 4))
        # Seek backwards truncates prefix stats exactly.
        back = dash.seek(50)
        points = dash._session.points
        self.assertEqual(back["fills"],
                         sum(p["fills"] for p in points))
        # Finish amends the final point; fills include final close.
        finished = dash.finish()
        points = dash._session.points
        self.assertEqual(finished["snapshot"]["fills"],
                         sum(p["fills"] for p in points))
        self.assertFalse(finished["snapshot"]["pre_final_close"])

    def test_grid_work_budget(self):
        candles = generate_sample_candles(count=20_000)
        grid = {"fast": list(range(1, 17)),
                "slow": list(range(20, 36))}
        with self.assertRaises(StrategyLabError):
            run_grid_search(candles, grid=grid)


class WindowEquivalenceTests(unittest.TestCase):
    """Sliding windows must reproduce the naive slice semantics."""

    def test_ma_and_breakout_match_naive(self):
        candles = generate_sample_candles(count=800, seed=3)
        account = PaperAccount()
        ma = MovingAverageCross(fast=5, slow=20, direction="both")
        closes, prev, expected = [], None, []
        for candle in candles:
            closes.append(candle.close)
            if len(closes) < 20:
                expected.append(None)
                continue
            diff = sum(closes[-5:]) / 5 - sum(closes[-20:]) / 20
            expected.append(
                "buy" if prev is not None and prev <= 0 < diff else
                "sell" if prev is not None and prev >= 0 > diff else
                None)
            prev = diff
        got = []
        for candle in candles:
            signal = ma.on_candle(candle, account)
            got.append(signal.side if signal else None)
        self.assertEqual(got, expected)

        breakout = Breakout(lookback=20, exit_lookback=10,
                            direction="both")
        highs, lows, expected = [], [], []
        for candle in candles:
            signal = None
            if len(highs) >= 20:
                if candle.close > max(highs[-20:]):
                    signal = "buy"
                elif candle.close < min(lows[-20:]):
                    signal = "sell"
            expected.append(signal)
            highs.append(candle.high)
            lows.append(candle.low)
        got = []
        for candle in candles:
            signal = breakout.on_candle(candle, account)
            got.append(signal.side if signal else None)
        self.assertEqual(got, expected)


class CandlesArgTests(unittest.TestCase):
    """M2: --candles validated before generation."""

    def test_cli_candles_bounds(self):
        for value in ("0", "-5", "100001", "999999999"):
            proc = _cli("replay", "--sample", "--candles", value)
            self.assertEqual(proc.returncode, 2, value)
            self.assertIn("--candles", proc.stderr)

    def test_generate_count_bounds(self):
        for value in (0, -1, 100_001, 1.5, True, "500"):
            with self.assertRaises(PaperTradingError):
                generate_sample_candles(count=value)


class TerminalInjectionTests(unittest.TestCase):
    """M3: inst_id/symbol whitelist, render stripping, repr caps."""

    def _write(self, tmp: str, document) -> Path:
        path = Path(tmp) / "candles.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def test_load_rejects_hostile_inst_id_and_bar(self):
        rows = [[i, 100, 101, 99, 100] for i in range(5)]
        with tempfile.TemporaryDirectory() as tmp:
            for meta in ({"inst_id": f"BTC{ESC}[31m-USDT-SWAP"},
                         {"inst_id": f"BTC{BIDI}-USDT-SWAP"},
                         {"inst_id": "btc-usdt-swap"},
                         {"inst_id": 123},
                         {"bar": f"1H{ESC}[2J"}):
                path = self._write(tmp, {**meta, "candles": rows})
                with self.assertRaises(CandleDataError, msg=str(meta)):
                    load_candles(path)

    def test_load_refuses_symlink_and_fifo(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = self._write(tmp, {"inst_id": "BTC-USDT-SWAP",
                                     "bar": "1H",
                                     "candles": [[0, 1, 1, 1, 1]]})
            link = Path(tmp) / "link.json"
            try:
                link.symlink_to(real)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks unavailable")
            with self.assertRaises(CandleDataError):
                load_candles(link)
            if hasattr(os, "mkfifo"):
                fifo = Path(tmp) / "fifo.json"
                os.mkfifo(fifo)
                with self.assertRaises(CandleDataError):
                    load_candles(fifo)  # must refuse, not hang

    def test_cli_output_strips_terminal_escapes(self):
        rows = [[i, 100 + i * 0.1, 101 + i * 0.1, 99 + i * 0.1,
                 100 + i * 0.1] for i in range(80)]
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, {
                "inst_id": "BTC-USDT-SWAP", "bar": "1H",
                "source": f"evil{ESC}[31m{BIDI}{ZW}source",
                "candles": rows})
            proc = _cli("replay", "--file", str(path), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn(ESC, proc.stdout)
            self.assertNotIn(BIDI, proc.stdout)
            self.assertNotIn(ZW, proc.stdout)
            # Parsed JSON value is unchanged (escaped, not stripped).
            payload = json.loads(proc.stdout)
            self.assertIn(BIDI, payload["meta"]["source"])

    def test_unknown_param_key_repr_truncated(self):
        hostile = ESC + "[31m" + "x" * 500
        spec = StrategySpec("ma_cross", {hostile: 1})
        with self.assertRaises(StrategyLabError) as ctx:
            spec.normalized_params()
        message = str(ctx.exception)
        self.assertNotIn(ESC, message)
        self.assertLess(len(message), 200)
        proc = _cli("replay", "--sample", "--candles", "100",
                    "--params-json",
                    json.dumps({hostile: 1}))
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn(ESC, proc.stderr)

    def test_symbol_prevalidation(self):
        for bad in ("btc-usdt-swap", f"BTC{ESC}-USDT", "", None, 42):
            with self.assertRaises(StrategyLabError):
                StrategySpec("ma_cross", symbol=bad)
            with self.assertRaises(ValueError):
                MovingAverageCross(symbol=bad)
            with self.assertRaises(ValueError):
                Breakout(symbol=bad)
            with self.assertRaises(ValueError):
                RsiMeanReversion(symbol=bad)
            with self.assertRaises(PaperLabError):
                run_circuit_breaker_drill(symbol=bad)


class RiskLimitsAndOverflowTests(unittest.TestCase):
    """M4: full-field limits, magnitude fences, overflow, allow_nan."""

    def test_risk_limits_all_fields(self):
        bad = [
            {"max_order_notional": float("inf")},
            {"max_total_notional": float("nan")},
            {"max_daily_loss": -1.0},
            {"max_leverage": float("inf")},
            {"max_leverage": 126.0},
            {"taker_fee_rate": 1.0},
            {"taker_fee_rate": -0.1},
            {"maker_fee_rate": float("nan")},
            {"slippage_bps": 10_000.0},
            {"slippage_bps": -1.0},
            {"maintenance_margin_rate": 1.0},
            {"maintenance_margin_rate": float("inf")},
            {"taker_fee_rate": "0.001"},
            {"slippage_bps": True},
        ]
        for kwargs in bad:
            with self.assertRaises(ValueError, msg=str(kwargs)):
                RiskLimits(**kwargs)
        # Boundary values inside the ranges are accepted.
        RiskLimits(taker_fee_rate=0.0, maker_fee_rate=0.0,
                   slippage_bps=0.0, maintenance_margin_rate=0.0)
        RiskLimits(slippage_bps=9_999.9, taker_fee_rate=0.999)

    def test_candle_magnitude_fence(self):
        for price in (1e13, 1e-13, float("inf"), float("nan")):
            rows = [Candle(i, price, price, price, price)
                    for i in range(40)]
            with self.assertRaises(StrategyLabError):
                replay_strategy(StrategySpec("ma_cross"), rows)
        with self.assertRaises(CandleDataError):
            parse_candle_rows({"code": "0", "data": [
                ["1", "nan", "1", "1", "1", "0", "0", "0", "1"]]})

    def test_equity_overflow_becomes_lab_error(self):
        # Magnitude fences (qty<=1e12, price<=1e12, cash<=1e15) make
        # replay equity overflow unreachable; the guards remain as
        # defense in depth and must convert, not emit inf/nan.
        from xg_platform.strategy_lab import build_scorecard
        with self.assertRaises(StrategyLabError):
            build_scorecard(
                [{"equity": 1e308, "position_qty": 0.0}],
                initial_cash=1e-300)
        with self.assertRaises(StrategyLabError):
            build_scorecard(
                [{"equity": float("inf"), "position_qty": 0.0}],
                initial_cash=10_000.0)
        dash = ReplayDashboardSession(StrategySpec("ma_cross"),
                                      _trend(100))
        dash.advance(10)
        dash._session.account.cash = float("inf")
        with self.assertRaises(PaperLabError):
            dash.snapshot()

    def test_cli_json_allow_nan_rc2(self):
        for args in (("replay", "--sample", "--candles", "100",
                      "--qty", "nan", "--json"),
                     ("replay", "--sample", "--candles", "100",
                      "--initial-cash", "inf", "--json"),
                     ("drill", "--qty", "nan", "--json")):
            proc = _cli(*args)
            self.assertEqual(proc.returncode, 2, args)
            self.assertNotIn("NaN", proc.stdout)
            self.assertNotIn("Infinity", proc.stdout)

    def test_cost_stress_beyond_fee_range(self):
        with self.assertRaises(PaperLabError):
            run_robustness_scan(
                StrategySpec("ma_cross"), _trend(200),
                limits=RiskLimits(taker_fee_rate=0.4),
                cost_multipliers=(3.0,))

    def test_save_replay_rejects_non_finite(self):
        result = replay_strategy(StrategySpec("ma_cross"), _trend(80))
        result["points"][0]["equity"] = float("inf")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(StrategyLabError):
                save_replay_result(result, data_dir=tmp)


class RobustnessAndLoadTests(unittest.TestCase):
    """M5: None rendering, malformed rows unified, CLI rc2."""

    def test_robustness_no_valid_neighbours_text_render(self):
        proc = _cli("robustness", "--sample", "--candles", "200",
                    "--params-json", '{"fast":19,"slow":20}',
                    "--perturbations", "20",
                    "--cost-multipliers", "2")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("None", proc.stdout)
        self.assertIn("insufficient", proc.stdout)

    def test_load_malformed_rows_unified(self):
        documents = [
            {"candles": [[0, 1, 1]]},                       # short row
            {"candles": [[0, "x", 1, 1, 1]]},               # non-numeric
            {"candles": [[0, None, 1, 1, 1]]},
            {"candles": [[0, True, 1, 1, 1]]},
            {"candles": [["1.5", 1, 1, 1, 1]]},             # bad ts
            {"candles": [[0, 100, 90, 110, 100]]},          # OHLC
            {"candles": [[0, 1, 1, 1, 1], [0, 1, 1, 1, 1]]},  # dup ts
            {"candles": "nope"},
            {"candles": [[0, 1e13, 1e13, 1e13, 1e13]]},     # magnitude
            ["not", "a", "dict"],
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for document in documents:
                path = Path(tmp) / "c.json"
                path.write_text(json.dumps(document), encoding="utf-8")
                with self.assertRaises(CandleDataError,
                                       msg=str(document)[:60]):
                    load_candles(path)
            path = Path(tmp) / "c.json"
            path.write_bytes(b"\xff\xfe not json")
            with self.assertRaises(CandleDataError):
                load_candles(path)

    def test_cli_malformed_file_rc2(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.json"
            path.write_text('{"candles": [[0, "x", 1, 1, 1]]}',
                            encoding="utf-8")
            proc = _cli("replay", "--file", str(path))
            self.assertEqual(proc.returncode, 2)
            self.assertNotIn("Traceback", proc.stderr)


class LowSeverityTests(unittest.TestCase):
    def test_params_deep_copy_and_candles_tuple(self):
        params = {"fast": 5, "slow": 20}
        spec = StrategySpec("ma_cross", params)
        params["fast"] = 99
        self.assertEqual(spec.normalized_params()["fast"], 5)
        candles = _trend(100)
        dash = ReplayDashboardSession(spec, candles)
        self.assertIsInstance(dash.candles, tuple)
        candles.clear()  # caller mutation cannot affect the session
        self.assertEqual(dash.total, 100)

    def test_seek_no_progress_guard(self):
        dash = ReplayDashboardSession(StrategySpec("ma_cross"),
                                      _trend(100))
        dash._session.step = lambda: None  # stuck session
        with self.assertRaises(PaperLabError):
            dash.seek(10)

    def test_drill_discloses_relaxed_caps(self):
        result = run_circuit_breaker_drill()
        params = result["parameters"]
        self.assertTrue(params["limits_relaxed_for_drill"])
        self.assertGreaterEqual(
            params["drill_risk_limits"]["max_order_notional"], 10_000)
        self.assertIn("隔离", params["isolation"])
        self.assertEqual(
            params["liquidation_scenario_limits"]["leverage"], 10.0)

    def test_pre_final_close_labelling(self):
        result = build_replay_dashboard(
            StrategySpec("ma_cross", qty=1.0), _trend(300),
            frame_every=50)
        self.assertTrue(result["final_frame_pre_final_close"])
        self.assertTrue(result["frames"][-1]["pre_final_close"])
        self.assertTrue(
            result["frames"][-1]["current"]["pre_final_close"])
        self.assertFalse(result["final_snapshot"]["pre_final_close"])

    def test_type_normalization(self):
        with self.assertRaises(StrategyLabError):
            StrategySpec("ma_cross", params=[("fast", 5)])
        with self.assertRaises(StrategyLabError):
            StrategySpec("ma_cross", {"fast": "5"}).normalized_params()
        with self.assertRaises(StrategyLabError):
            replay_strategy(StrategySpec("ma_cross"), "not candles")
        with self.assertRaises(StrategyLabError):
            run_grid_search(_trend(100), grid={"fast": 5})
        with self.assertRaises(PaperLabError):
            run_robustness_scan(StrategySpec("ma_cross"), _trend(100),
                                perturbations=None)
        with self.assertRaises(ValueError):
            MovingAverageCross(fast=5.5, slow=20)
        with self.assertRaises(ValueError):
            Breakout(lookback="20")
        with self.assertRaises(PaperTradingError):
            run_backtest(MovingAverageCross(), [object()])

    def test_robust_base_nonprofitable_capped_at_watch(self):
        def fake_replay(candidate, rows, **kwargs):
            params = candidate.normalized_params()
            base = params == {"fast": 5, "slow": 20} \
                and kwargs.get("limits") is None
            card = {
                "score": 50.0 if base else 55.0, "grade": "C",
                "total_return_pct": -1.0 if base else 5.0,
                "max_drawdown_pct": 2.0, "sharpe": 0.5, "trades": 10,
                "win_rate_pct": 60.0, "fees_paid": 1.0,
                "risk_rejections": 0,
            }
            return {"scorecard": card}

        with mock.patch.object(paper_lab, "replay_strategy",
                               side_effect=fake_replay):
            result = run_robustness_scan(
                StrategySpec("ma_cross"), _trend(200),
                cost_multipliers=())
        self.assertEqual(result["summary"]["verdict"], "watch")
        self.assertTrue(any("基准收益非正" in flag
                            for flag in result["summary"]["flags"]))

    def test_save_load_roundtrip_still_works(self):
        candles = generate_sample_candles(count=50)
        with tempfile.TemporaryDirectory() as tmp:
            path = save_candles(candles, "BTC-USDT-SWAP", "1H",
                                directory=tmp)
            meta, loaded = load_candles(path)
        self.assertEqual(meta["inst_id"], "BTC-USDT-SWAP")
        self.assertEqual(len(loaded), 50)


if __name__ == "__main__":
    unittest.main()
