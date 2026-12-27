"""Backtest strategies and comparison (offline simulation only).

Example strategies on the paper-trading framework: moving-average
cross (in ``paper_trading``), RSI mean reversion, and Donchian
breakout. Each supports ``direction="long"`` (default) and
``direction="both"`` (long/short, flips on reversal).
``compare_strategies`` runs long-only and long/short variants on one
dataset; ``parameter_sensitivity`` sweeps small parameter grids. All
results are simulated; nothing here can place a real order.
"""
from __future__ import annotations

import math
from collections import deque
from typing import Any, Callable

from xg_platform.paper_trading import (
    Candle, MovingAverageCross, PaperAccount, PaperTradingError,
    RiskLimits, Signal, _check_strategy_common, _finite_number,
    _positive_number, check_candle, is_valid_symbol, run_backtest)


class RsiMeanReversion:
    """Buy when RSI falls to/below oversold; close when it recovers to
    the exit level. Wilder-smoothed RSI. ``direction="both"`` mirrors:
    short at/above ``overbought``, cover at ``100 - exit_level``;
    entries flip any opposite position in one order."""

    def __init__(self, *, period: int = 14, oversold: float = 30.0,
                 exit_level: float = 55.0, overbought: float = 70.0,
                 qty: float = 0.1, leverage: float = 1.0,
                 symbol: str = "BTC-USDT-SWAP", direction: str = "long"):
        if isinstance(period, bool) or not isinstance(period, int):
            raise ValueError("period must be an integer")
        if period < 2:
            raise ValueError("period must be >= 2")
        oversold = _finite_number(oversold, "oversold")
        exit_level = _finite_number(exit_level, "exit_level")
        overbought = _finite_number(overbought, "overbought")
        if not 0 < oversold < exit_level < 100:
            raise ValueError("require 0 < oversold < exit_level < 100")
        if not exit_level < overbought < 100:
            raise ValueError("require exit_level < overbought < 100")
        if direction not in ("long", "both"):
            raise ValueError("direction must be 'long' or 'both'")
        _check_strategy_common(qty, leverage, symbol)
        self.period, self.oversold = period, oversold
        self.exit_level, self.overbought = exit_level, overbought
        self.qty, self.leverage, self.symbol = qty, leverage, symbol
        self.direction = direction
        self._prev_close: float | None = None
        self._avg_gain: float | None = None
        self._avg_loss: float | None = None
        self._changes = 0

    def _rsi(self, close: float) -> float | None:
        if self._prev_close is None:
            self._prev_close = close
            return None
        change = close - self._prev_close
        self._prev_close = close
        gain, loss = max(change, 0.0), max(-change, 0.0)
        self._changes += 1
        if self._avg_gain is None:
            # Accumulate simple averages over the first `period` changes.
            n = self._changes
            self._avg_gain = ((self._avg_gain or 0.0) * (n - 1)
                              + gain) / n
            self._avg_loss = ((self._avg_loss or 0.0) * (n - 1)
                              + loss) / n
            if n < self.period:
                return None
        else:
            p = self.period
            self._avg_gain = (self._avg_gain * (p - 1) + gain) / p
            self._avg_loss = (self._avg_loss * (p - 1) + loss) / p
        if self._avg_loss == 0:
            return 100.0
        rs = self._avg_gain / self._avg_loss
        return 100.0 - 100.0 / (1.0 + rs)

    def on_candle(self, candle: Candle,
                  account: PaperAccount) -> Signal | None:
        rsi = self._rsi(candle.close)
        if rsi is None:
            return None
        pos = account.positions.get(self.symbol)
        held = pos.qty if pos is not None else 0.0
        if rsi <= self.oversold and held <= 0:
            return Signal("buy", self.qty + abs(held), self.leverage)
        if self.direction == "both" and rsi >= self.overbought \
                and held >= 0:
            return Signal("sell", self.qty + abs(held), self.leverage)
        if held > 0 and rsi >= self.exit_level:
            return Signal("close", abs(held), pos.leverage)
        if held < 0 and rsi <= 100.0 - self.exit_level:
            return Signal("close", abs(held), pos.leverage)
        return None


class Breakout:
    """Donchian breakout: buy on a close above the prior ``lookback``
    highs; close on a fall below the prior ``exit_lookback`` lows.
    ``direction="both"`` mirrors: short below the prior ``lookback``
    lows, cover above the prior ``exit_lookback`` highs; entries flip
    any opposite position in one order."""

    def __init__(self, *, lookback: int = 20, exit_lookback: int = 10,
                 qty: float = 0.1, leverage: float = 1.0,
                 symbol: str = "BTC-USDT-SWAP", direction: str = "long"):
        if isinstance(lookback, bool) or not isinstance(lookback, int) \
                or isinstance(exit_lookback, bool) \
                or not isinstance(exit_lookback, int):
            raise ValueError("lookbacks must be integers")
        if lookback < 2 or exit_lookback < 1:
            raise ValueError("lookbacks too small")
        if direction not in ("long", "both"):
            raise ValueError("direction must be 'long' or 'both'")
        _check_strategy_common(qty, leverage, symbol)
        self.lookback, self.exit_lookback = lookback, exit_lookback
        self.qty, self.leverage, self.symbol = qty, leverage, symbol
        self.direction = direction
        # Monotonic deques of (index, value): channel max/min in
        # amortized O(1) per candle instead of re-scanning window
        # slices (quadratic on large lookbacks).  Entries only ever
        # hold prior candles, preserving the no-lookahead semantics.
        self._max_high: deque[tuple[int, float]] = deque()
        self._min_low: deque[tuple[int, float]] = deque()
        self._exit_min_low: deque[tuple[int, float]] = deque()
        self._exit_max_high: deque[tuple[int, float]] = deque()
        self._seen = 0

    @staticmethod
    def _push(window: deque[tuple[int, float]], index: int,
              value: float, *, want_max: bool) -> None:
        while window and ((window[-1][1] <= value) if want_max
                          else (window[-1][1] >= value)):
            window.pop()
        window.append((index, value))

    @staticmethod
    def _evict(window: deque[tuple[int, float]], oldest: int) -> None:
        while window and window[0][0] < oldest:
            window.popleft()

    def on_candle(self, candle: Candle,
                  account: PaperAccount) -> Signal | None:
        signal = None
        pos = account.positions.get(self.symbol)
        held = pos.qty if pos is not None else 0.0
        index = self._seen
        if index >= self.lookback:
            self._evict(self._max_high, index - self.lookback)
            self._evict(self._min_low, index - self.lookback)
            self._evict(self._exit_min_low, index - self.exit_lookback)
            self._evict(self._exit_max_high, index - self.exit_lookback)
            channel_high = self._max_high[0][1]
            channel_low = self._min_low[0][1]
            exit_low = self._exit_min_low[0][1]
            exit_high = self._exit_max_high[0][1]
            if candle.close > channel_high and held <= 0:
                signal = Signal("buy", self.qty + abs(held),
                                self.leverage)
            elif self.direction == "both" \
                    and candle.close < channel_low and held >= 0:
                signal = Signal("sell", self.qty + abs(held),
                                self.leverage)
            elif held > 0 and candle.close < exit_low:
                signal = Signal("close", abs(held), pos.leverage)
            elif held < 0 and candle.close > exit_high:
                signal = Signal("close", abs(held), pos.leverage)
        self._push(self._max_high, index, float(candle.high),
                   want_max=True)
        self._push(self._min_low, index, float(candle.low),
                   want_max=False)
        self._push(self._exit_min_low, index, float(candle.low),
                   want_max=False)
        self._push(self._exit_max_high, index, float(candle.high),
                   want_max=True)
        self._seen += 1
        return signal


def default_strategies(symbol: str = "BTC-USDT-SWAP", qty: float = 0.1,
                       leverage: float = 1.0) -> list[tuple[str, Any]]:
    return [
        ("ma_cross(5,20)", MovingAverageCross(
            fast=5, slow=20, qty=qty, leverage=leverage, symbol=symbol)),
        ("ma_cross_ls(5,20)", MovingAverageCross(
            fast=5, slow=20, qty=qty, leverage=leverage, symbol=symbol,
            direction="both")),
        ("rsi_reversion(14,30,55)", RsiMeanReversion(
            qty=qty, leverage=leverage, symbol=symbol)),
        ("rsi_reversion_ls(14,30,70)", RsiMeanReversion(
            qty=qty, leverage=leverage, symbol=symbol,
            direction="both")),
        ("breakout(20,10)", Breakout(
            qty=qty, leverage=leverage, symbol=symbol)),
        ("breakout_ls(20,10)", Breakout(
            qty=qty, leverage=leverage, symbol=symbol,
            direction="both")),
    ]


def compare_strategies(candles: list[Candle], *,
                       symbol: str = "BTC-USDT-SWAP", qty: float = 0.1,
                       leverage: float = 1.0,
                       initial_cash: float = 10_000.0,
                       limits: RiskLimits | None = None
                       ) -> list[dict[str, Any]]:
    """Run every default strategy on the same dataset, same account
    terms. Buy-and-hold is included as a reference row (no fees)."""
    if not is_valid_symbol(symbol):
        raise PaperTradingError(f"invalid symbol: {symbol!r:.64}")
    cash = _positive_number(initial_cash, "initial_cash", 1e15)
    if isinstance(candles, (str, bytes)) or candles is None:
        raise PaperTradingError("candles must be a sequence of Candle")
    try:
        checked = [check_candle(candle) for candle in candles]
    except TypeError:
        raise PaperTradingError(
            "candles must be a sequence of Candle") from None
    rows: list[dict[str, Any]] = []
    for name, strategy in default_strategies(symbol, qty, leverage):
        report = run_backtest(strategy, checked, symbol=symbol,
                              initial_cash=cash, limits=limits)
        rows.append({"strategy": name, **report})
    if len(checked) >= 2 and checked[0].close > 0:
        final_equity = cash * checked[-1].close / checked[0].close
        if not math.isfinite(final_equity):
            raise PaperTradingError("buy-and-hold equity overflow")
        rows.append({
            "strategy": "buy_and_hold(ref)",
            "simulated": True,
            "candles": len(checked),
            "initial_cash": cash,
            "final_equity": round(final_equity, 4),
            "total_return_pct": round(
                (checked[-1].close / checked[0].close - 1) * 100, 4),
            "max_drawdown_pct": None,
            "trades": 0, "wins": 0, "win_rate_pct": 0.0,
            "fees_paid": 0.0, "risk_rejections": 0,
        })
    return rows


def parameter_sensitivity(candles: list[Candle], *,
                          symbol: str = "BTC-USDT-SWAP",
                          qty: float = 0.1, leverage: float = 1.0,
                          initial_cash: float = 10_000.0,
                          limits: RiskLimits | None = None
                          ) -> list[dict[str, Any]]:
    """Small deterministic parameter grids per strategy family."""
    if not is_valid_symbol(symbol):
        raise PaperTradingError(f"invalid symbol: {symbol!r:.64}")
    initial_cash = _positive_number(initial_cash, "initial_cash", 1e15)
    grids: list[tuple[str, Callable[[], Any]]] = []
    for fast, slow in ((3, 10), (5, 20), (10, 30), (20, 60)):
        grids.append((f"ma_cross({fast},{slow})", lambda f=fast, s=slow:
                      MovingAverageCross(fast=f, slow=s, qty=qty,
                                         leverage=leverage,
                                         symbol=symbol)))
    for period, oversold in ((7, 25.0), (14, 30.0), (14, 35.0),
                             (21, 30.0)):
        grids.append((f"rsi({period},{oversold:g})",
                      lambda p=period, o=oversold: RsiMeanReversion(
                          period=p, oversold=o, qty=qty,
                          leverage=leverage, symbol=symbol)))
    for lookback in (10, 20, 40):
        grids.append((f"breakout({lookback})",
                      lambda n=lookback: Breakout(
                          lookback=n, exit_lookback=max(1, n // 2),
                          qty=qty, leverage=leverage, symbol=symbol)))
    rows = []
    for name, factory in grids:
        report = run_backtest(factory(), candles, symbol=symbol,
                              initial_cash=initial_cash, limits=limits)
        rows.append({
            "variant": name,
            "total_return_pct": report["total_return_pct"],
            "max_drawdown_pct": report["max_drawdown_pct"],
            "trades": report["trades"],
            "win_rate_pct": report["win_rate_pct"],
            "fees_paid": report["fees_paid"],
        })
    return rows
