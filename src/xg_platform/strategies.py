"""Backtest strategies and comparison (offline simulation only).

Long-only example strategies on the paper-trading framework:
moving-average cross (in ``paper_trading``), RSI mean reversion, and
Donchian breakout. ``compare_strategies`` runs them on one dataset;
``parameter_sensitivity`` sweeps small parameter grids. All results are
simulated; nothing here can place a real order.
"""
from __future__ import annotations

from typing import Any, Callable

from xg_platform.paper_trading import (
    Candle, MovingAverageCross, PaperAccount, RiskLimits, Signal,
    run_backtest)


class RsiMeanReversion:
    """Buy when RSI falls to/below oversold; close when it recovers to
    the exit level. Wilder-smoothed RSI."""

    def __init__(self, *, period: int = 14, oversold: float = 30.0,
                 exit_level: float = 55.0, qty: float = 0.1,
                 leverage: float = 1.0, symbol: str = "BTC-USDT-SWAP"):
        if period < 2:
            raise ValueError("period must be >= 2")
        if not 0 < oversold < exit_level < 100:
            raise ValueError("require 0 < oversold < exit_level < 100")
        self.period, self.oversold = period, oversold
        self.exit_level = exit_level
        self.qty, self.leverage, self.symbol = qty, leverage, symbol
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
        if rsi <= self.oversold and (pos is None or pos.qty <= 0):
            return Signal("buy", self.qty, self.leverage)
        if rsi >= self.exit_level and pos is not None and pos.qty > 0:
            return Signal("close", abs(pos.qty), pos.leverage)
        return None


class Breakout:
    """Donchian breakout: buy on a close above the prior ``lookback``
    highs; close on a fall below the prior ``exit_lookback`` lows."""

    def __init__(self, *, lookback: int = 20, exit_lookback: int = 10,
                 qty: float = 0.1, leverage: float = 1.0,
                 symbol: str = "BTC-USDT-SWAP"):
        if lookback < 2 or exit_lookback < 1:
            raise ValueError("lookbacks too small")
        self.lookback, self.exit_lookback = lookback, exit_lookback
        self.qty, self.leverage, self.symbol = qty, leverage, symbol
        self._highs: list[float] = []
        self._lows: list[float] = []

    def on_candle(self, candle: Candle,
                  account: PaperAccount) -> Signal | None:
        signal = None
        pos = account.positions.get(self.symbol)
        if len(self._highs) >= self.lookback:
            channel_high = max(self._highs[-self.lookback:])
            channel_low = min(self._lows[-self.exit_lookback:])
            if candle.close > channel_high and (
                    pos is None or pos.qty <= 0):
                signal = Signal("buy", self.qty, self.leverage)
            elif candle.close < channel_low and pos is not None \
                    and pos.qty > 0:
                signal = Signal("close", abs(pos.qty), pos.leverage)
        self._highs.append(candle.high)
        self._lows.append(candle.low)
        return signal


def default_strategies(symbol: str = "BTC-USDT-SWAP", qty: float = 0.1,
                       leverage: float = 1.0) -> list[tuple[str, Any]]:
    return [
        ("ma_cross(5,20)", MovingAverageCross(
            fast=5, slow=20, qty=qty, leverage=leverage, symbol=symbol)),
        ("rsi_reversion(14,30,55)", RsiMeanReversion(
            qty=qty, leverage=leverage, symbol=symbol)),
        ("breakout(20,10)", Breakout(
            qty=qty, leverage=leverage, symbol=symbol)),
    ]


def compare_strategies(candles: list[Candle], *,
                       symbol: str = "BTC-USDT-SWAP", qty: float = 0.1,
                       leverage: float = 1.0,
                       initial_cash: float = 10_000.0,
                       limits: RiskLimits | None = None
                       ) -> list[dict[str, Any]]:
    """Run every default strategy on the same dataset, same account
    terms. Buy-and-hold is included as a reference row (no fees)."""
    rows: list[dict[str, Any]] = []
    for name, strategy in default_strategies(symbol, qty, leverage):
        report = run_backtest(strategy, candles, symbol=symbol,
                              initial_cash=initial_cash, limits=limits)
        rows.append({"strategy": name, **report})
    if len(candles) >= 2 and candles[0].close > 0:
        rows.append({
            "strategy": "buy_and_hold(ref)",
            "simulated": True,
            "candles": len(candles),
            "initial_cash": initial_cash,
            "final_equity": round(
                initial_cash * candles[-1].close / candles[0].close, 4),
            "total_return_pct": round(
                (candles[-1].close / candles[0].close - 1) * 100, 4),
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
