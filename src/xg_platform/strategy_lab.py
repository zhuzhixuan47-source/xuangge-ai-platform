"""Strategy laboratory and paper replay analytics (simulation only).

This module deepens the offline paper-trading layer without creating any
path to a real exchange:

* parameter grid search with a chronological in-sample/out-of-sample
  split (the in-sample segment only warms up indicators for the
  out-of-sample run; it never trades there and no future candle leaks
  backwards);
* a transparent strategy scorecard (return, drawdown, Sharpe, win
  rate, turnover and supporting diagnostics);
* candle-by-candle paper replay whose position/equity points can be
  persisted to a local SQLite table for the dashboard;
* a risk report (drawdown attribution, losing-streak analysis and a
  conservative *simulated* position-size suggestion).

Everything is local computation over caller-supplied candles.  There is
no network code, no credential handling and no real-order path.  Results
are historical simulation only and are not investment advice.
"""
from __future__ import annotations

import copy
import itertools
import json
import math
import os
import re
import sqlite3
import statistics
import uuid
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from xg_platform.paper_trading import (
    Candle, MovingAverageCross, PaperAccount, PaperTradingError,
    RiskLimits, RiskRejectedError, Signal, check_candle,
    is_valid_symbol)
from xg_platform.strategies import Breakout, RsiMeanReversion

_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_DIR = _ROOT / "data"
REPLAY_DB_NAME = "paper_replay.sqlite3"
MAX_CANDLES = 100_000
MAX_GRID_COMBINATIONS = 256
MAX_GRID_VALUES = 20
MAX_REPLAY_POINTS = 100_000
# Window/period parameters beyond the candle cap can never signal;
# bounding them keeps the work budget honest (R7 budget factor).
MAX_WINDOW_PARAM = MAX_CANDLES
# Total candle-runs across one grid search (in + out + warmup).
MAX_GRID_WORK = 5_000_000
_RUN_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
DISCLAIMER = "模拟结果，非实盘、非投资建议；历史模拟不代表未来收益。"


class StrategyLabError(ValueError):
    """Invalid lab input or unavailable persisted replay data."""


def _short_repr(value: Any, limit: int = 64) -> str:
    """repr() truncated: hostile keys/values in error messages must
    not flood the terminal (repr already escapes control/bidi)."""
    text = repr(value)
    return text if len(text) <= limit else text[:limit - 1] + "…"


# ------------------------------------------------------------------ specs
@dataclass(frozen=True)
class StrategySpec:
    """Serializable description of one built-in simulated strategy."""

    family: str
    params: Mapping[str, float | int] = field(default_factory=dict)
    direction: str = "long"
    qty: float = 0.1
    leverage: float = 1.0
    symbol: str = "BTC-USDT-SWAP"

    def __post_init__(self) -> None:
        # Fail fast (symbol/direction/family whitelist) and deep-copy
        # params: the frozen dataclass must not alias a caller-owned
        # mutable mapping that can change under a running replay.
        if self.family not in _DEFAULT_PARAMS:
            raise StrategyLabError(
                f"unknown strategy family: {_short_repr(self.family)}")
        if self.direction not in ("long", "both"):
            raise StrategyLabError(
                "direction must be 'long' or 'both'")
        if not is_valid_symbol(self.symbol):
            raise StrategyLabError(
                f"invalid symbol: {_short_repr(self.symbol)}")
        _positive_finite(self.qty, "qty", 1e12)
        _positive_finite(self.leverage, "leverage", 125.0)
        if self.params is None:
            object.__setattr__(self, "params", {})
        elif not isinstance(self.params, Mapping):
            raise StrategyLabError("params must be a mapping")
        else:
            object.__setattr__(
                self, "params", copy.deepcopy(dict(self.params)))

    def normalized_params(self) -> dict[str, float | int]:
        return _validate_params(self.family, self.params)

    @property
    def name(self) -> str:
        params = self.normalized_params()
        rendered = ",".join(f"{key}={_format_param(params[key])}"
                            for key in sorted(params))
        suffix = "_ls" if self.direction == "both" else ""
        return f"{self.family}{suffix}({rendered})"

    def create(self):
        params = self.normalized_params()
        common = {
            "qty": _positive_finite(self.qty, "qty", 1e12),
            "leverage": _positive_finite(self.leverage, "leverage"),
            "symbol": self.symbol,
            "direction": self.direction,
        }
        if self.family == "ma_cross":
            return MovingAverageCross(
                fast=int(params["fast"]), slow=int(params["slow"]),
                **common)
        if self.family == "rsi_reversion":
            return RsiMeanReversion(
                period=int(params["period"]),
                oversold=float(params["oversold"]),
                exit_level=float(params["exit_level"]),
                overbought=float(params["overbought"]), **common)
        if self.family == "breakout":
            return Breakout(
                lookback=int(params["lookback"]),
                exit_lookback=int(params["exit_lookback"]), **common)
        raise StrategyLabError(
            f"unknown strategy family: {_short_repr(self.family)}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "family": self.family,
            "name": self.name,
            "params": self.normalized_params(),
            "direction": self.direction,
            "qty": self.qty,
            "leverage": self.leverage,
            "symbol": self.symbol,
        }


_DEFAULT_PARAMS: dict[str, dict[str, float | int]] = {
    "ma_cross": {"fast": 5, "slow": 20},
    "rsi_reversion": {
        "period": 14, "oversold": 30.0, "exit_level": 55.0,
        "overbought": 70.0,
    },
    "breakout": {"lookback": 20, "exit_lookback": 10},
}
_INT_PARAMS = {"fast", "slow", "period", "lookback", "exit_lookback"}


def _format_param(value: float | int) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


def _positive_finite(value: Any, name: str,
                     maximum: float | None = None) -> float:
    if isinstance(value, bool) or isinstance(value, (str, bytes)):
        raise StrategyLabError(f"{name} must be a positive finite number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise StrategyLabError(
            f"{name} must be a positive finite number") from None
    if not math.isfinite(number) or number <= 0 \
            or (maximum is not None and number > maximum):
        bound = f" <= {maximum:g}" if maximum is not None else ""
        raise StrategyLabError(
            f"{name} must be a positive finite number{bound}")
    return number


def _validate_params(family: str,
                     params: Mapping[str, Any] | None
                     ) -> dict[str, float | int]:
    if family not in _DEFAULT_PARAMS:
        raise StrategyLabError(
            f"unknown strategy family: {_short_repr(family)}")
    if params is not None and not isinstance(params, Mapping):
        raise StrategyLabError("params must be a mapping")
    supplied = dict(params or {})
    if any(not isinstance(key, str) for key in supplied):
        raise StrategyLabError("parameter names must be strings")
    unknown = sorted(set(supplied) - set(_DEFAULT_PARAMS[family]))
    if unknown:
        # repr + truncation: unknown keys are attacker-controlled
        # text headed for the terminal.
        shown = ", ".join(_short_repr(key, 48) for key in unknown[:8])
        if len(unknown) > 8:
            shown += f", …(+{len(unknown) - 8} more)"
        raise StrategyLabError(
            f"unknown {family} parameter(s): {shown}")
    merged = {**_DEFAULT_PARAMS[family], **supplied}
    normalized: dict[str, float | int] = {}
    for key, raw in merged.items():
        if isinstance(raw, bool) or isinstance(raw, (str, bytes)):
            raise StrategyLabError(f"{key} must be numeric")
        try:
            value = float(raw)
        except (TypeError, ValueError, OverflowError):
            raise StrategyLabError(f"{key} must be numeric") from None
        if not math.isfinite(value):
            raise StrategyLabError(f"{key} must be finite")
        if key in _INT_PARAMS:
            if not value.is_integer():
                raise StrategyLabError(f"{key} must be an integer")
            if not 1 <= value <= MAX_WINDOW_PARAM:
                raise StrategyLabError(
                    f"{key} must be between 1 and {MAX_WINDOW_PARAM}")
            normalized[key] = int(value)
        else:
            normalized[key] = value
    # Reuse each strategy constructor's domain checks without trading.
    try:
        if family == "ma_cross":
            MovingAverageCross(fast=int(normalized["fast"]),
                               slow=int(normalized["slow"]))
        elif family == "rsi_reversion":
            RsiMeanReversion(
                period=int(normalized["period"]),
                oversold=float(normalized["oversold"]),
                exit_level=float(normalized["exit_level"]),
                overbought=float(normalized["overbought"]))
        else:
            Breakout(lookback=int(normalized["lookback"]),
                     exit_lookback=int(normalized["exit_lookback"]))
    except ValueError as exc:
        raise StrategyLabError(str(exc)) from None
    return normalized


def _validate_candles(candles: Sequence[Candle], *, minimum: int = 2
                      ) -> list[Candle]:
    if isinstance(candles, (str, bytes)) or candles is None:
        raise StrategyLabError("candles must be a sequence of Candle")
    try:
        rows = list(candles)
    except TypeError:
        raise StrategyLabError(
            "candles must be a sequence of Candle") from None
    if len(rows) < minimum:
        raise StrategyLabError(
            f"at least {minimum} candles are required")
    if len(rows) > MAX_CANDLES:
        raise StrategyLabError(f"candle count exceeds {MAX_CANDLES}")
    previous_ts: int | None = None
    for candle in rows:
        try:
            check_candle(candle)
        except (PaperTradingError, ValueError) as exc:
            raise StrategyLabError(str(exc)) from None
        if candle.high < max(candle.open, candle.close) \
                or candle.low > min(candle.open, candle.close) \
                or candle.high < candle.low:
            raise StrategyLabError("candle OHLC values are inconsistent")
        if previous_ts is not None and candle.ts <= previous_ts:
            raise StrategyLabError(
                "candles must be strictly ascending by timestamp")
        previous_ts = candle.ts
    return rows


def _day_key(candle: Candle) -> str:
    return str(candle.ts // 86_400_000 if candle.ts > 10**11
               else candle.ts // 24)


# ------------------------------------------------------------------ replay
class PaperReplaySession:
    """Advance a paper account exactly one supplied candle at a time.

    ``warmup_candles`` update only strategy indicator state against a
    flat dummy account.  They do not create positions, fills, fees or
    equity points in the measured replay.
    """

    def __init__(self, spec: StrategySpec, candles: Sequence[Candle], *,
                 initial_cash: float = 10_000.0,
                 limits: RiskLimits | None = None,
                 warmup_candles: Sequence[Candle] = (),
                 periods_per_year: float = 8760.0):
        if not isinstance(spec, StrategySpec):
            raise StrategyLabError("spec must be a StrategySpec")
        self.spec = spec
        # tuple: caller cannot mutate the replay input mid-run.
        self.candles = tuple(_validate_candles(candles, minimum=1))
        self.initial_cash = _positive_finite(initial_cash, "initial_cash", 1e15)
        self.periods_per_year = _positive_finite(
            periods_per_year, "periods_per_year", 1e7)
        self.account = PaperAccount(initial_cash=self.initial_cash,
                                    limits=limits)
        self.strategy = spec.create()
        warmup = _validate_candles(warmup_candles, minimum=0) \
            if warmup_candles else []
        if warmup and warmup[-1].ts >= self.candles[0].ts:
            raise StrategyLabError(
                "warmup candles must precede replay candles")
        dummy = PaperAccount(initial_cash=self.initial_cash, limits=limits)
        for candle in warmup:
            dummy.on_price(spec.symbol, candle.close, day=_day_key(candle))
            self.strategy.on_candle(candle, dummy)
        self.warmup_candles = len(warmup)
        self.index = 0
        self.points: list[dict[str, Any]] = []
        # Incremental audit cursor: step() scans only audit entries
        # appended since the previous candle, not the whole trail
        # (the old per-candle full scan was quadratic).
        self._audit_cursor = 0
        self.risk_rejections = 0
        self.turnover_notional = 0.0
        self.exposure_candles = 0
        self.holding_periods: list[int] = []
        self._position_open_index: int | None = None
        self._peak_equity = self.initial_cash
        self._finished = False

    @property
    def done(self) -> bool:
        return self.index >= len(self.candles)

    @property
    def final_close_applied(self) -> bool:
        return self._finished

    def step(self) -> dict[str, Any] | None:
        """Process one candle and return its persisted point."""
        if self.done:
            return None
        candle = self.candles[self.index]
        self.account.on_price(self.spec.symbol, candle.close,
                              day=_day_key(candle))
        signal = self.strategy.on_candle(candle, self.account)
        rejected = False
        if signal is not None:
            try:
                self._apply_signal(signal)
            except RiskRejectedError:
                rejected = True
                self.risk_rejections += 1
        new_audit = self.account.audit[self._audit_cursor:]
        self._audit_cursor = len(self.account.audit)
        fills = [a for a in new_audit if a.get("event") == "fill"]
        for fill in fills:
            self.turnover_notional += abs(float(fill["qty"])) \
                * float(fill["price"])
        if not math.isfinite(self.turnover_notional):
            raise StrategyLabError("turnover overflow during replay")
        point = self._point(candle, signal=signal, rejected=rejected,
                            fills=len(fills))
        self.points.append(point)
        self.index += 1
        return dict(point)

    def _apply_signal(self, signal: Signal) -> None:
        symbol = self.spec.symbol
        if signal.side == "close":
            if symbol in self.account.positions:
                self.account.close_position(symbol)
            return
        if signal.side not in ("buy", "sell"):
            raise StrategyLabError(
                f"unknown signal side: {_short_repr(signal.side)}")
        pos = self.account.positions.get(symbol)
        held = pos.qty if pos is not None else 0.0
        if held and (held > 0) != (signal.side == "buy") \
                and signal.qty > abs(held):
            # Same flip decomposition as run_backtest: each leg faces
            # the paper account's caps/risk checks independently.
            self.account.close_position(symbol)
            self.account.place_order(
                symbol=symbol, side=signal.side,
                qty=signal.qty - abs(held), leverage=signal.leverage)
        else:
            self.account.place_order(
                symbol=symbol, side=signal.side, qty=signal.qty,
                leverage=signal.leverage)

    def _point(self, candle: Candle, *, signal: Signal | None,
               rejected: bool, fills: int) -> dict[str, Any]:
        pos = self.account.positions.get(self.spec.symbol)
        qty = pos.qty if pos is not None else 0.0
        if qty != 0:
            self.exposure_candles += 1
            if self._position_open_index is None:
                self._position_open_index = self.index
        elif self._position_open_index is not None:
            self.holding_periods.append(
                self.index - self._position_open_index + 1)
            self._position_open_index = None
        equity = self.account.equity()
        if not math.isfinite(equity) \
                or not math.isfinite(self.account.cash):
            raise StrategyLabError("equity overflow during replay")
        self._peak_equity = max(self._peak_equity, equity)
        drawdown_pct = ((self._peak_equity - equity)
                        / self._peak_equity * 100
                        if self._peak_equity > 0 else 0.0)
        return {
            "index": self.index,
            "ts": int(candle.ts),
            "open": float(candle.open),
            "high": float(candle.high),
            "low": float(candle.low),
            "close": float(candle.close),
            "equity": round(equity, 6),
            "cash": round(self.account.cash, 6),
            "position_qty": round(qty, 10),
            "position_side": "long" if qty > 0 else
                             "short" if qty < 0 else "flat",
            "avg_entry": round(pos.avg_entry, 6) if pos else None,
            "unrealized_pnl": round(
                pos.unrealized(candle.close), 6) if pos else 0.0,
            "realized_pnl": round(self.account.realized_pnl, 6),
            "fees_paid": round(self.account.fees_paid, 6),
            "used_margin": round(self.account.used_margin(), 6),
            "total_notional": round(self.account.total_notional(), 6),
            "drawdown_pct": round(drawdown_pct, 6),
            "signal": signal.side if signal else None,
            "fills": fills,
            "risk_rejected": rejected,
            "final_close": False,
        }

    def run_all(self, *, close_at_end: bool = True) -> dict[str, Any]:
        while not self.done:
            self.step()
        return self.result(close_at_end=close_at_end)

    def result(self, *, close_at_end: bool = True) -> dict[str, Any]:
        if not self.done:
            raise StrategyLabError(
                "replay is not complete; call step() until done")
        if close_at_end and not self._finished:
            self._finished = True
            if self.spec.symbol in self.account.positions:
                candle = self.candles[-1]
                self.account.on_price(self.spec.symbol, candle.close)
                fill = self.account.close_position(self.spec.symbol)
                self.turnover_notional += abs(fill.qty) * fill.price
                if self._position_open_index is not None:
                    self.holding_periods.append(
                        len(self.candles) - self._position_open_index)
                    self._position_open_index = None
                if self.points:
                    # Keep one point per candle: amend the final point
                    # to the post-close account state.
                    final = self._point(candle, signal=None,
                                        rejected=False, fills=1)
                    final["index"] = self.points[-1]["index"]
                    final["signal"] = self.points[-1]["signal"]
                    final["fills"] = self.points[-1]["fills"] + 1
                    final["final_close"] = True
                    self.points[-1] = final
        scorecard = build_scorecard(
            self.points, initial_cash=self.initial_cash,
            closed_trade_pnls=self.account.closed_trades,
            fees_paid=self.account.fees_paid,
            turnover_notional=self.turnover_notional,
            risk_rejections=self.risk_rejections,
            exposure_candles=self.exposure_candles,
            holding_periods=self.holding_periods,
            periods_per_year=self.periods_per_year)
        return {
            "simulated": True,
            "disclaimer": DISCLAIMER,
            "strategy": self.spec.to_dict(),
            "symbol": self.spec.symbol,
            "candles": len(self.candles),
            "warmup_candles": self.warmup_candles,
            "initial_cash": self.initial_cash,
            "periods_per_year": self.periods_per_year,
            "points": [dict(p) for p in self.points],
            "closed_trade_pnls": [round(float(v), 6)
                                  for v in self.account.closed_trades],
            "scorecard": scorecard,
            "risk_report": build_risk_report(
                self.points, scorecard=scorecard,
                closed_trade_pnls=self.account.closed_trades,
                current_qty=self.spec.qty,
                leverage=self.spec.leverage,
                last_close=self.candles[-1].close),
            "account_status": self.account.status(),
        }


def replay_strategy(spec: StrategySpec, candles: Sequence[Candle], *,
                    initial_cash: float = 10_000.0,
                    limits: RiskLimits | None = None,
                    warmup_candles: Sequence[Candle] = (),
                    periods_per_year: float = 8760.0) -> dict[str, Any]:
    return PaperReplaySession(
        spec, candles, initial_cash=initial_cash, limits=limits,
        warmup_candles=warmup_candles,
        periods_per_year=periods_per_year).run_all()


# ---------------------------------------------------------------- scorecard
def _clamp(value: float, low: float, high: float) -> float:
    return min(high, max(low, value))


def build_scorecard(points: Sequence[Mapping[str, Any]], *,
                    initial_cash: float,
                    closed_trade_pnls: Sequence[float] = (),
                    fees_paid: float = 0.0,
                    turnover_notional: float = 0.0,
                    risk_rejections: int = 0,
                    exposure_candles: int | None = None,
                    holding_periods: Sequence[int] = (),
                    periods_per_year: float = 8760.0) -> dict[str, Any]:
    """Transparent simulated scorecard; score is comparative, not advice."""
    initial = _positive_finite(initial_cash, "initial_cash", 1e15)
    periods = _positive_finite(periods_per_year, "periods_per_year", 1e7)
    try:
        equities = [float(p["equity"]) for p in points] or [initial]
    except (TypeError, ValueError, KeyError, OverflowError):
        raise StrategyLabError("scorecard points malformed") from None
    if any(not math.isfinite(v) for v in equities) \
            or not math.isfinite(float(fees_paid)) \
            or not math.isfinite(float(turnover_notional)):
        raise StrategyLabError("scorecard inputs must be finite")
    final_equity = equities[-1]
    total_return_pct = (final_equity / initial - 1) * 100
    peak = initial
    max_drawdown_pct = 0.0
    for equity in equities:
        peak = max(peak, equity)
        if peak > 0:
            max_drawdown_pct = max(
                max_drawdown_pct, (peak - equity) / peak * 100)
    returns: list[float] = []
    previous = initial
    for equity in equities:
        if previous > 0:
            returns.append(equity / previous - 1)
        previous = equity
    if len(returns) >= 2:
        mean_return = statistics.fmean(returns)
        stdev = statistics.pstdev(returns)
        sharpe = (mean_return / stdev * math.sqrt(periods)
                  if stdev > 0 else 0.0)
        volatility_pct = stdev * math.sqrt(periods) * 100
    else:
        sharpe = 0.0
        volatility_pct = 0.0
    try:
        pnls = [float(v) for v in closed_trade_pnls]
    except (TypeError, ValueError, OverflowError):
        raise StrategyLabError("closed trade pnls malformed") from None
    if any(not math.isfinite(v) for v in pnls):
        raise StrategyLabError("closed trade pnls must be finite")
    wins = sum(1 for v in pnls if v > 0)
    losses = sum(1 for v in pnls if v < 0)
    gross_profit = sum(v for v in pnls if v > 0)
    gross_loss = abs(sum(v for v in pnls if v < 0))
    profit_factor = (gross_profit / gross_loss if gross_loss > 0
                     else None)
    turnover_ratio = turnover_notional / initial if initial else 0.0
    if exposure_candles is None:
        exposure_candles = sum(
            1 for p in points if float(p.get("position_qty") or 0) != 0)
    exposure_pct = (exposure_candles / len(points) * 100
                    if points else 0.0)

    # Deliberately simple, auditable 0..100 comparative score.  It does
    # not certify a strategy and a high score can still be overfit.
    return_points = (_clamp(total_return_pct, -25, 25) + 25) / 50 * 25
    sharpe_points = (_clamp(sharpe, -2, 2) + 2) / 4 * 20
    drawdown_points = 20 * (1 - _clamp(max_drawdown_pct, 0, 40) / 40)
    win_points = (wins / len(pnls) * 15) if pnls else 0.0
    turnover_points = 10 * (1 - _clamp(turnover_ratio, 0, 20) / 20)
    sample_points = 10 * _clamp(len(pnls) / 20, 0, 1)
    score = _clamp(return_points + sharpe_points + drawdown_points
                   + win_points + turnover_points + sample_points,
                   0, 100)
    if len(pnls) < 5:
        grade = "样本不足"
    elif score >= 75:
        grade = "A"
    elif score >= 60:
        grade = "B"
    elif score >= 45:
        grade = "C"
    else:
        grade = "D"
    if not all(math.isfinite(v) for v in (
            total_return_pct, max_drawdown_pct, sharpe,
            volatility_pct, turnover_ratio)):
        raise StrategyLabError("scorecard overflow")
    return {
        "simulated": True,
        "score": round(score, 2),
        "grade": grade,
        "score_components": {
            "return": round(return_points, 2),
            "sharpe": round(sharpe_points, 2),
            "drawdown": round(drawdown_points, 2),
            "win_rate": round(win_points, 2),
            "turnover": round(turnover_points, 2),
            "sample_size": round(sample_points, 2),
            "note": "组件为相对比较分，非收益承诺或实盘许可",
        },
        "initial_cash": round(initial, 4),
        "final_equity": round(final_equity, 4),
        "total_return_pct": round(total_return_pct, 4),
        "max_drawdown_pct": round(max_drawdown_pct, 4),
        "sharpe": round(sharpe, 4),
        "annualized_volatility_pct": round(volatility_pct, 4),
        "periods_per_year": periods,
        "trades": len(pnls),
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round(wins / len(pnls) * 100, 2) if pnls else 0.0,
        "profit_factor": (round(profit_factor, 4)
                          if profit_factor is not None else None),
        "expectancy": round(statistics.fmean(pnls), 4) if pnls else 0.0,
        "average_win": round(gross_profit / wins, 4) if wins else 0.0,
        "average_loss": round(-gross_loss / losses, 4) if losses else 0.0,
        "fees_paid": round(float(fees_paid), 4),
        "turnover_notional": round(float(turnover_notional), 4),
        "turnover_ratio": round(turnover_ratio, 4),
        "exposure_pct": round(exposure_pct, 2),
        "average_holding_candles": round(
            statistics.fmean(holding_periods), 2) if holding_periods else None,
        "risk_rejections": int(risk_rejections),
        "candles": len(points),
    }


# ---------------------------------------------------------------- risk
def _losing_streaks(pnls: Sequence[float]) -> dict[str, Any]:
    longest = current = 0
    longest_loss = current_loss = 0.0
    streaks: list[dict[str, Any]] = []
    start: int | None = None
    for index, pnl in enumerate(pnls):
        if pnl < 0:
            if start is None:
                start = index
                current = 0
                current_loss = 0.0
            current += 1
            current_loss += pnl
            if current > longest:
                longest = current
                longest_loss = current_loss
        else:
            if start is not None:
                streaks.append({
                    "start_trade": start + 1,
                    "end_trade": index,
                    "length": current,
                    "pnl": round(current_loss, 4),
                })
                start = None
            current = 0
            current_loss = 0.0
    if start is not None:
        streaks.append({
            "start_trade": start + 1,
            "end_trade": len(pnls),
            "length": current,
            "pnl": round(current_loss, 4),
        })
    return {
        "max_consecutive_losses": longest,
        "max_losing_streak_pnl": round(longest_loss, 4),
        "current_consecutive_losses": current if pnls and pnls[-1] < 0 else 0,
        "streaks": streaks,
    }


def build_risk_report(points: Sequence[Mapping[str, Any]], *,
                      scorecard: Mapping[str, Any],
                      closed_trade_pnls: Sequence[float] = (),
                      current_qty: float = 0.1,
                      leverage: float = 1.0,
                      last_close: float | None = None,
                      target_max_drawdown_pct: float = 10.0
                      ) -> dict[str, Any]:
    """Drawdown attribution and conservative simulated sizing guidance."""
    target = _positive_finite(target_max_drawdown_pct,
                              "target_max_drawdown_pct")
    if target > 100:
        raise StrategyLabError("target_max_drawdown_pct must be <= 100")
    rows = list(points)
    peak_equity = float(scorecard.get("initial_cash") or 0)
    peak_index = -1
    best: dict[str, Any] = {
        "peak_index": None, "trough_index": None, "recovery_index": None,
        "peak_ts": None, "trough_ts": None, "recovery_ts": None,
        "peak_equity": round(peak_equity, 4), "trough_equity": None,
        "drawdown_amount": 0.0, "drawdown_pct": 0.0,
        "duration_candles": 0, "recovered": True,
    }
    running_peak = peak_equity
    running_peak_index = -1
    for index, point in enumerate(rows):
        equity = float(point["equity"])
        if equity >= running_peak:
            running_peak = equity
            running_peak_index = index
        drawdown = running_peak - equity
        drawdown_pct = drawdown / running_peak * 100 \
            if running_peak > 0 else 0.0
        if drawdown_pct > float(best["drawdown_pct"]):
            best = {
                "peak_index": running_peak_index,
                "trough_index": index,
                "recovery_index": None,
                "peak_ts": rows[running_peak_index]["ts"]
                if running_peak_index >= 0 else None,
                "trough_ts": point["ts"],
                "recovery_ts": None,
                "peak_equity": round(running_peak, 4),
                "trough_equity": round(equity, 4),
                "drawdown_amount": round(drawdown, 4),
                "drawdown_pct": round(drawdown_pct, 4),
                "duration_candles": index - running_peak_index,
                "recovered": False,
            }
    if best["trough_index"] is not None:
        trough = int(best["trough_index"])
        peak_value = float(best["peak_equity"])
        for index in range(trough + 1, len(rows)):
            if float(rows[index]["equity"]) >= peak_value:
                best["recovery_index"] = index
                best["recovery_ts"] = rows[index]["ts"]
                best["recovered"] = True
                best["duration_candles"] = index - int(best["peak_index"])
                break
        trough_point = rows[trough]
        best["trough_position_qty"] = trough_point.get("position_qty")
        best["trough_position_side"] = trough_point.get("position_side")
        best["trough_unrealized_pnl"] = trough_point.get(
            "unrealized_pnl")
        best["trough_realized_pnl"] = trough_point.get("realized_pnl")
        best["fees_paid_by_trough"] = trough_point.get("fees_paid")
        best["attribution"] = (
            "回撤由权益曲线峰谷差计算；谷底未实现/已实现盈亏与"
            "累计手续费见本节字段，手续费不是回撤的唯一来源。")
    else:
        best["attribution"] = "样本内未出现权益回撤。"

    pnls = [float(v) for v in closed_trade_pnls]
    streak = _losing_streaks(pnls)
    max_dd = float(scorecard.get("max_drawdown_pct") or 0)
    scale = 1.0
    reasons: list[str] = []
    if max_dd > target:
        scale = min(scale, target / max_dd)
        reasons.append(
            f"最大回撤 {max_dd:.2f}% 高于模拟目标 {target:.2f}%，"
            "按比例降仓")
    if int(streak["max_consecutive_losses"]) >= 5:
        scale = min(scale, 0.5)
        reasons.append("最长连亏达到 5 笔，模拟仓位上限减半")
    if int(scorecard.get("trades") or 0) < 10:
        scale = min(scale, 0.5)
        reasons.append("已平仓样本少于 10 笔，模拟仓位上限减半")
    if float(scorecard.get("total_return_pct") or 0) <= 0:
        scale = min(scale, 0.5)
        reasons.append("样本总收益非正，不放大模拟仓位")
    scale = _clamp(scale, 0.05, 1.0)
    qty = _positive_finite(current_qty, "current_qty", 1e12)
    lev = _positive_finite(leverage, "leverage", 125.0)
    suggested_qty = qty * scale
    suggested_leverage = min(lev, 3.0 if max_dd > target else lev)
    return {
        "simulated": True,
        "disclaimer": DISCLAIMER,
        "max_drawdown": best,
        "losing_streak": streak,
        "largest_loss": round(min(pnls), 4) if pnls else 0.0,
        "largest_win": round(max(pnls), 4) if pnls else 0.0,
        "fees_paid": scorecard.get("fees_paid"),
        "turnover_ratio": scorecard.get("turnover_ratio"),
        "exposure_pct": scorecard.get("exposure_pct"),
        "risk_rejections": scorecard.get("risk_rejections"),
        "position_suggestion": {
            "scope": "仅模拟盘参数建议，不构成投资建议，不可直接用于实盘",
            "current_qty": qty,
            "suggested_qty": round(suggested_qty, 8),
            "scale": round(scale, 4),
            "current_leverage": lev,
            "suggested_max_leverage": suggested_leverage,
            "suggested_notional": (
                round(suggested_qty * float(last_close), 4)
                if last_close else None),
            "target_max_drawdown_pct": target,
            "reasons": reasons or ["未触发降仓规则；仍不建议放大仓位"],
            "never_increases_position": True,
        },
    }


# ---------------------------------------------------------------- grid lab
def default_parameter_grid(family: str) -> dict[str, list[float | int]]:
    if family == "ma_cross":
        return {"fast": [3, 5, 8, 10], "slow": [10, 20, 30, 60]}
    if family == "rsi_reversion":
        return {"period": [7, 14, 21], "oversold": [25.0, 30.0, 35.0]}
    if family == "breakout":
        return {"lookback": [10, 20, 40],
                "exit_lookback": [5, 10, 20]}
    raise StrategyLabError(
        f"unknown strategy family: {_short_repr(family)}")


def _grid_specs(family: str, grid: Mapping[str, Sequence[Any]] | None,
                *, direction: str, qty: float, leverage: float,
                symbol: str) -> list[StrategySpec]:
    if grid is not None and not isinstance(grid, Mapping):
        raise StrategyLabError("grid must be a mapping")
    raw_grid = dict(grid or default_parameter_grid(family))
    defaults = _DEFAULT_PARAMS.get(family)
    if defaults is None:
        raise StrategyLabError(
            f"unknown strategy family: {_short_repr(family)}")
    if any(not isinstance(key, str) for key in raw_grid):
        raise StrategyLabError("grid parameter names must be strings")
    unknown = sorted(set(raw_grid) - set(defaults))
    if unknown:
        shown = ", ".join(_short_repr(key, 48) for key in unknown[:8])
        if len(unknown) > 8:
            shown += f", …(+{len(unknown) - 8} more)"
        raise StrategyLabError(f"unknown grid parameter(s): {shown}")
    keys = sorted(raw_grid)
    values: list[list[Any]] = []
    combinations = 1
    for key in keys:
        if not isinstance(raw_grid[key], (list, tuple)):
            raise StrategyLabError(
                f"grid {key} must be a list of values")
        options = list(raw_grid[key])
        if not options or len(options) > MAX_GRID_VALUES:
            raise StrategyLabError(
                f"grid {key} must contain 1..{MAX_GRID_VALUES} values")
        # Preserve caller order while removing exact duplicates.
        unique: list[Any] = []
        for option in options:
            if option not in unique:
                unique.append(option)
        values.append(unique)
        combinations *= len(unique)
    if combinations > MAX_GRID_COMBINATIONS:
        raise StrategyLabError(
            f"grid combinations exceed {MAX_GRID_COMBINATIONS}")
    specs: list[StrategySpec] = []
    seen: set[str] = set()
    invalid = 0
    for combo in itertools.product(*values) if keys else [()]:
        params = dict(zip(keys, combo))
        try:
            spec = StrategySpec(
                family=family, params=params, direction=direction,
                qty=qty, leverage=leverage, symbol=symbol)
            normalized = spec.normalized_params()
            spec.create()  # validates qty/leverage/direction too
        except (StrategyLabError, ValueError):
            invalid += 1
            continue
        identity = json.dumps(normalized, sort_keys=True)
        if identity in seen:
            continue
        seen.add(identity)
        specs.append(StrategySpec(
            family=family, params=normalized, direction=direction,
            qty=qty, leverage=leverage, symbol=symbol))
    if not specs:
        raise StrategyLabError("parameter grid contains no valid strategy")
    return specs


def _overfit_assessment(in_sample: Mapping[str, Any],
                        out_sample: Mapping[str, Any]) -> dict[str, Any]:
    flags: list[str] = []
    is_return = float(in_sample["total_return_pct"])
    oos_return = float(out_sample["total_return_pct"])
    is_sharpe = float(in_sample["sharpe"])
    oos_sharpe = float(out_sample["sharpe"])
    is_dd = float(in_sample["max_drawdown_pct"])
    oos_dd = float(out_sample["max_drawdown_pct"])
    if is_return > 0 and oos_return <= 0:
        flags.append("样本内盈利但样本外非盈利")
    elif is_return > 0 and oos_return < is_return * 0.5:
        flags.append("样本外收益衰减超过 50%")
    if is_sharpe > 0 and oos_sharpe < is_sharpe * 0.5:
        flags.append("样本外夏普衰减超过 50%")
    if oos_dd > max(is_dd * 1.5, is_dd + 5):
        flags.append("样本外最大回撤显著放大")
    if int(out_sample["trades"]) < 5:
        flags.append("样本外已平仓交易少于 5 笔")
    if int(in_sample["trades"]) < 5:
        flags.append("样本内已平仓交易少于 5 笔")
    degradation = None
    if is_return > 0:
        degradation = round((1 - oos_return / is_return) * 100, 2)
    if len(flags) >= 3:
        level = "高"
    elif flags:
        level = "中"
    else:
        level = "低"
    return {
        "level": level,
        "flags": flags,
        "return_degradation_pct": degradation,
        "return_gap_pct_points": round(is_return - oos_return, 4),
        "sharpe_gap": round(is_sharpe - oos_sharpe, 4),
        "drawdown_gap_pct_points": round(oos_dd - is_dd, 4),
    }


def run_grid_search(candles: Sequence[Candle], *,
                    family: str = "ma_cross",
                    grid: Mapping[str, Sequence[Any]] | None = None,
                    direction: str = "long",
                    train_ratio: float = 0.7,
                    symbol: str = "BTC-USDT-SWAP",
                    qty: float = 0.1, leverage: float = 1.0,
                    initial_cash: float = 10_000.0,
                    limits: RiskLimits | None = None,
                    periods_per_year: float = 8760.0) -> dict[str, Any]:
    """Chronological grid search with out-of-sample validation.

    Ranking for the headline candidate uses in-sample score only.  The
    best out-of-sample row is also reported, explicitly as exploratory,
    because selecting on the test segment would itself overfit.
    """
    rows = _validate_candles(candles, minimum=60)
    if isinstance(train_ratio, bool) \
            or isinstance(train_ratio, (str, bytes)):
        raise StrategyLabError("train_ratio must be between 0.5 and 0.9")
    try:
        ratio = float(train_ratio)
    except (TypeError, ValueError, OverflowError):
        raise StrategyLabError(
            "train_ratio must be between 0.5 and 0.9") from None
    if not math.isfinite(ratio) or not 0.5 <= ratio <= 0.9:
        raise StrategyLabError("train_ratio must be between 0.5 and 0.9")
    split = int(round(len(rows) * ratio))
    if split < 30 or len(rows) - split < 20:
        raise StrategyLabError("not enough candles for in/out split")
    train, test = rows[:split], rows[split:]
    specs = _grid_specs(family, grid, direction=direction, qty=qty,
                        leverage=leverage, symbol=symbol)
    # Work budget (R7): combinations x (in + out + warmup) candle-runs.
    work = len(specs) * (len(rows) + len(train))
    if work > MAX_GRID_WORK:
        raise StrategyLabError(
            f"grid search work budget exceeded ({work} candle-runs "
            f"> {MAX_GRID_WORK}); reduce candles or grid size")
    candidates: list[dict[str, Any]] = []
    for spec in specs:
        in_result = replay_strategy(
            spec, train, initial_cash=initial_cash, limits=limits,
            periods_per_year=periods_per_year)
        out_result = replay_strategy(
            spec, test, initial_cash=initial_cash, limits=limits,
            warmup_candles=train, periods_per_year=periods_per_year)
        in_card = in_result["scorecard"]
        out_card = out_result["scorecard"]
        candidates.append({
            "strategy": spec.to_dict(),
            "in_sample": in_card,
            "out_of_sample": out_card,
            "overfit": _overfit_assessment(in_card, out_card),
        })
    by_in = sorted(
        candidates,
        key=lambda r: (r["in_sample"]["score"],
                       r["in_sample"]["total_return_pct"]),
        reverse=True)
    by_out = sorted(
        candidates,
        key=lambda r: (r["out_of_sample"]["score"],
                       r["out_of_sample"]["total_return_pct"]),
        reverse=True)
    for rank, row in enumerate(by_in, 1):
        row["in_sample_rank"] = rank
    for rank, row in enumerate(by_out, 1):
        row["out_of_sample_rank"] = rank
    best_in = by_in[0]
    profitable_oos = sum(
        1 for r in candidates
        if r["out_of_sample"]["total_return_pct"] > 0)
    median_oos_return = statistics.median(
        r["out_of_sample"]["total_return_pct"] for r in candidates)
    high_overfit = sum(1 for r in candidates
                       if r["overfit"]["level"] == "高")
    return {
        "simulated": True,
        "disclaimer": DISCLAIMER,
        "family": family,
        "direction": direction,
        "symbol": symbol,
        "candles": len(rows),
        "split": {
            "train_ratio": ratio,
            "train_candles": len(train),
            "test_candles": len(test),
            "train_first_ts": train[0].ts,
            "train_last_ts": train[-1].ts,
            "test_first_ts": test[0].ts,
            "test_last_ts": test[-1].ts,
            "warmup": "样本内仅预热样本外指标，不在样本外预热期交易",
        },
        "candidate_count": len(candidates),
        "best_in_sample": best_in,
        "best_out_of_sample_exploratory": by_out[0],
        "candidates": by_in,
        "overfit_summary": {
            "best_in_sample_out_of_sample_rank":
                best_in["out_of_sample_rank"],
            "profitable_out_of_sample": profitable_oos,
            "profitable_out_of_sample_pct": round(
                profitable_oos / len(candidates) * 100, 2),
            "median_out_of_sample_return_pct": round(
                median_oos_return, 4),
            "high_overfit_candidates": high_overfit,
            "warning": (
                "按样本外挑最优会把测试集变成训练集；"
                "best_out_of_sample_exploratory 仅供探索，"
                "不能据此宣称策略有效。"),
        },
    }


# ---------------------------------------------------------------- storage
def _replay_db_path(data_dir: str | Path | None = None) -> Path:
    return Path(data_dir or DEFAULT_DATA_DIR) / REPLAY_DB_NAME


def _ensure_replay_schema(db: sqlite3.Connection) -> None:
    db.executescript("""
        CREATE TABLE IF NOT EXISTS paper_replay_runs (
            run_id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            strategy_name TEXT NOT NULL,
            family TEXT NOT NULL,
            symbol TEXT NOT NULL,
            candles INTEGER NOT NULL,
            warmup_candles INTEGER NOT NULL,
            initial_cash REAL NOT NULL,
            final_equity REAL NOT NULL,
            total_return_pct REAL NOT NULL,
            max_drawdown_pct REAL NOT NULL,
            score REAL NOT NULL,
            summary_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS paper_replay_points (
            run_id TEXT NOT NULL,
            idx INTEGER NOT NULL,
            ts INTEGER NOT NULL,
            close REAL NOT NULL,
            equity REAL NOT NULL,
            cash REAL NOT NULL,
            position_qty REAL NOT NULL,
            position_side TEXT NOT NULL,
            avg_entry REAL,
            unrealized_pnl REAL NOT NULL,
            realized_pnl REAL NOT NULL,
            fees_paid REAL NOT NULL,
            drawdown_pct REAL NOT NULL,
            signal TEXT,
            fills INTEGER NOT NULL,
            risk_rejected INTEGER NOT NULL,
            PRIMARY KEY (run_id, idx),
            FOREIGN KEY (run_id) REFERENCES paper_replay_runs(run_id)
                ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_paper_replay_runs_created
            ON paper_replay_runs(created_at DESC);
    """)


def save_replay_result(result: Mapping[str, Any], *,
                       data_dir: str | Path | None = None,
                       run_id: str | None = None,
                       created_at: str | None = None) -> str:
    """Persist one replay run and every position/equity point."""
    if not isinstance(result, Mapping):
        raise StrategyLabError("replay result must be a mapping")
    points = result.get("points")
    scorecard = result.get("scorecard")
    strategy = result.get("strategy")
    if not isinstance(points, list) or not points \
            or len(points) > MAX_REPLAY_POINTS:
        raise StrategyLabError("replay points missing or too many")
    if not isinstance(scorecard, Mapping) \
            or not isinstance(strategy, Mapping):
        raise StrategyLabError("replay result missing scorecard/strategy")
    identifier = run_id or f"replay-{uuid.uuid4().hex[:16]}"
    if not isinstance(identifier, str) or not _RUN_ID.match(identifier):
        raise StrategyLabError("invalid replay run_id")
    timestamp = created_at or datetime.now(timezone.utc).isoformat()
    if not isinstance(timestamp, str) or len(timestamp) > 64:
        raise StrategyLabError("invalid created_at")
    summary = {
        key: result.get(key) for key in (
            "simulated", "disclaimer", "strategy", "symbol", "candles",
            "warmup_candles", "initial_cash", "periods_per_year",
            "closed_trade_pnls", "scorecard", "risk_report",
            "account_status")
    }
    try:
        summary_json = json.dumps(summary, ensure_ascii=False,
                                  allow_nan=False)
        point_rows = [(
            identifier, int(p["index"]), int(p["ts"]),
            float(p["close"]), float(p["equity"]),
            float(p["cash"]), float(p["position_qty"]),
            str(p["position_side"]),
            (float(p["avg_entry"])
             if p.get("avg_entry") is not None else None),
            float(p["unrealized_pnl"]),
            float(p["realized_pnl"]), float(p["fees_paid"]),
            float(p["drawdown_pct"]), p.get("signal"),
            int(p.get("fills") or 0),
            1 if p.get("risk_rejected") else 0,
        ) for p in points]
        run_numbers = [
            float(result.get("initial_cash") or 0),
            float(scorecard.get("final_equity") or 0),
            float(scorecard.get("total_return_pct") or 0),
            float(scorecard.get("max_drawdown_pct") or 0),
            float(scorecard.get("score") or 0)]
    except (TypeError, ValueError, KeyError, AttributeError,
            OverflowError):
        raise StrategyLabError(
            "replay result malformed or non-finite") from None
    if any(not math.isfinite(v) for v in run_numbers) or any(
            isinstance(v, float) and not math.isfinite(v)
            for row in point_rows for v in row):
        raise StrategyLabError("replay result malformed or non-finite")
    path = _replay_db_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=30)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        _ensure_replay_schema(db)
        with db:
            db.execute(
                "DELETE FROM paper_replay_points WHERE run_id=?",
                (identifier,))
            db.execute(
                "INSERT OR REPLACE INTO paper_replay_runs VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (identifier, timestamp, str(strategy.get("name") or ""),
                 str(strategy.get("family") or ""),
                 str(result.get("symbol") or ""), len(points),
                 int(result.get("warmup_candles") or 0),
                 *run_numbers, summary_json))
            db.executemany(
                "INSERT INTO paper_replay_points VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", point_rows)
    return identifier


def collect_replay(data_dir: str | Path | None = None, *,
                   limit_runs: int = 5,
                   max_points: int = 240) -> dict[str, Any]:
    """Read-only dashboard aggregation; missing/corrupt data degrades."""
    empty = {"available": False, "runs": [], "latest": None,
             "points": [], "error": None}
    path = _replay_db_path(data_dir)
    if not path.is_file():
        return empty
    try:
        with closing(sqlite3.connect(
                Path(path).expanduser().resolve()
                    .as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            runs = [dict(row) for row in db.execute(
                "SELECT run_id, created_at, strategy_name, family, symbol, "
                "candles, warmup_candles, initial_cash, final_equity, "
                "total_return_pct, max_drawdown_pct, score "
                "FROM paper_replay_runs ORDER BY created_at DESC, run_id DESC "
                "LIMIT ?", (max(1, min(int(limit_runs), 20)),))]
            if not runs:
                return empty
            latest_row = db.execute(
                "SELECT summary_json FROM paper_replay_runs "
                "WHERE run_id=?", (runs[0]["run_id"],)).fetchone()
            summary = json.loads(latest_row[0]) if latest_row else {}
            total = int(runs[0]["candles"])
            step = max(1, math.ceil(total / max(2, int(max_points))))
            points = [dict(row) for row in db.execute(
                "SELECT idx, ts, close, equity, cash, position_qty, "
                "position_side, avg_entry, unrealized_pnl, realized_pnl, "
                "fees_paid, drawdown_pct, signal, fills, risk_rejected "
                "FROM paper_replay_points WHERE run_id=? AND "
                "(idx % ? = 0 OR idx = ?) ORDER BY idx",
                (runs[0]["run_id"], step, total - 1))]
        return {
            "available": True,
            "runs": runs,
            "latest": {**runs[0], "summary": summary},
            "points": points,
            "error": None,
        }
    except Exception as exc:  # dashboard must degrade, never crash
        return {**empty, "error": type(exc).__name__}
