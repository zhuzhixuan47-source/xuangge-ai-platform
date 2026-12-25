"""Long/short (direction='both') strategy tests, offline simulation."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.paper_trading import (  # noqa: E402
    Candle, MovingAverageCross, PaperAccount, RiskLimits,
    generate_sample_candles, run_backtest)
from xg_platform.strategies import (  # noqa: E402
    Breakout, RsiMeanReversion, compare_strategies)

SYMBOL = "BTC-USDT-SWAP"


def candles_from_closes(closes):
    return [Candle(i, c, c, c, c) for i, c in enumerate(closes)]


class ShortPositionTests(unittest.TestCase):
    def test_short_open_close_profit_and_loss(self):
        account = PaperAccount(initial_cash=10_000.0)
        account.on_price(SYMBOL, 100.0)
        account.place_order(symbol=SYMBOL, side="sell", qty=1.0)
        self.assertLess(account.positions[SYMBOL].qty, 0)
        account.on_price(SYMBOL, 90.0)  # price falls: short profits
        fill = account.close_position(SYMBOL)
        self.assertGreater(fill.realized_pnl, 0)
        self.assertNotIn(SYMBOL, account.positions)
        # Losing short: price rises after entry.
        account.on_price(SYMBOL, 100.0)
        account.place_order(symbol=SYMBOL, side="sell", qty=1.0)
        account.on_price(SYMBOL, 110.0)
        fill = account.close_position(SYMBOL)
        self.assertLess(fill.realized_pnl, 0)

    def test_risk_limits_apply_to_shorts(self):
        account = PaperAccount(
            initial_cash=10_000.0,
            limits=RiskLimits(max_order_notional=500.0))
        account.on_price(SYMBOL, 100.0)
        with self.assertRaises(Exception):
            account.place_order(symbol=SYMBOL, side="sell", qty=10.0)
        self.assertTrue(any(e["event"] == "risk_rejected"
                            for e in account.audit))
        # Kill switch blocks opening a short, allows covering.
        account.place_order(symbol=SYMBOL, side="sell", qty=1.0)
        account.engage_kill_switch()
        with self.assertRaises(Exception):
            account.place_order(symbol=SYMBOL, side="sell", qty=1.0)
        account.close_position(SYMBOL)  # reducing still allowed
        self.assertNotIn(SYMBOL, account.positions)


class LongShortStrategyTests(unittest.TestCase):
    def test_ma_cross_both_shorts_downtrend_and_flips(self):
        closes = [100.0] * 25 + [100.0 - i for i in range(1, 21)] \
            + [80.0 + i * 2 for i in range(1, 21)]
        candles = candles_from_closes(closes)
        both = run_backtest(
            MovingAverageCross(fast=3, slow=10, qty=1.0,
                               direction="both"), candles)
        long_only = run_backtest(
            MovingAverageCross(fast=3, slow=10, qty=1.0), candles)
        self.assertGreaterEqual(both["trades"], 2)  # short + flip/close
        self.assertGreater(both["total_return_pct"],
                           long_only["total_return_pct"])

    def test_rsi_both_shorts_overbought(self):
        closes = [100.0] * 20 + [100.0 + i * 2 for i in range(1, 16)] \
            + [130.0 - i * 2 for i in range(1, 21)]
        rows = run_backtest(
            RsiMeanReversion(qty=1.0, direction="both"),
            candles_from_closes(closes))
        self.assertGreaterEqual(rows["trades"], 1)

    def test_breakout_both_shorts_channel_break_down(self):
        closes = [100.0] * 30 + [90.0, 88.0, 99.0]
        report = run_backtest(
            Breakout(qty=1.0, direction="both"),
            candles_from_closes(closes))
        self.assertGreaterEqual(report["trades"], 1)
        long_only = run_backtest(
            Breakout(qty=1.0), candles_from_closes(closes))
        self.assertEqual(long_only["trades"], 0)

    def test_direction_validation(self):
        for factory in (MovingAverageCross, RsiMeanReversion, Breakout):
            with self.assertRaises(ValueError):
                factory(direction="short")
        with self.assertRaises(ValueError):
            RsiMeanReversion(overbought=50.0)

    def test_compare_includes_long_short_rows_deterministic(self):
        candles = generate_sample_candles(count=500, seed=42)
        first = compare_strategies(candles)
        self.assertEqual(first, compare_strategies(candles))
        names = [r["strategy"] for r in first]
        self.assertEqual(len(names), 7)  # 3 long + 3 long/short + ref
        for expected in ("ma_cross_ls(5,20)", "rsi_reversion_ls(14,30,70)",
                         "breakout_ls(20,10)"):
            self.assertIn(expected, names)
        by_name = {r["strategy"]: r for r in first}
        # Down-trending synthetic set: long/short MA and breakout beat
        # their long-only counterparts (seed 42, deterministic).
        self.assertGreater(by_name["ma_cross_ls(5,20)"]
                           ["total_return_pct"],
                           by_name["ma_cross(5,20)"]["total_return_pct"])
        self.assertGreater(by_name["breakout_ls(20,10)"]
                           ["total_return_pct"],
                           by_name["breakout(20,10)"]["total_return_pct"])


if __name__ == "__main__":
    unittest.main()
