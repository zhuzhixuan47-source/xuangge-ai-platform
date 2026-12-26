"""Quant research deepening (local simulation only, zero real funds).

Multi-timeframe candle resampling/alignment, multi-asset portfolio
backtests (equal weight / risk parity), position-sizing formulas
(volatility targeting, capped fractional Kelly), a portfolio drawdown
circuit breaker, and report analytics (monthly returns, rolling
Sharpe, correlation matrix).

Isolation guarantees: pure local computation over caller-supplied
candles.  No network code, no credential handling, no OKX import and
no real-order path.  Weights are computed only from trailing data
(no lookahead).  Every result is labelled simulated; historical
simulation is not investment advice and no strategy here is validated
for live trading.
"""
from __future__ import annotations

import math
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

from xg_platform.paper_trading import Candle

DISCLAIMER = "模拟结果，非实盘、非投资建议；历史模拟不代表未来收益。"
MAX_CANDLES = 100_000
MAX_ASSETS = 16
BAR_MINUTES = {
    "1m": 1, "5m": 5, "15m": 15, "30m": 30,
    "1H": 60, "4H": 240, "1D": 1440,
}
# Synthetic candles carry small hourly indices instead of ms epochs;
# they are mapped onto this base only for calendar grouping.
_SYNTHETIC_BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


class QuantResearchError(ValueError):
    """Invalid quant-research input."""


def _finite(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise QuantResearchError(f"{name} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise QuantResearchError(
            f"{name} must be a finite number") from None
    if not math.isfinite(number):
        raise QuantResearchError(f"{name} must be a finite number")
    return number


def _validate_candles(candles: Sequence[Candle], *,
                      minimum: int = 2) -> list[Candle]:
    rows = list(candles)
    if len(rows) < minimum:
        raise QuantResearchError(f"at least {minimum} candles required")
    if len(rows) > MAX_CANDLES:
        raise QuantResearchError(f"candle count exceeds {MAX_CANDLES}")
    previous: int | None = None
    for candle in rows:
        values = (candle.open, candle.high, candle.low, candle.close)
        if any(isinstance(v, bool) or not math.isfinite(float(v))
               or float(v) <= 0 for v in values):
            raise QuantResearchError("candle prices must be positive/finite")
        if candle.high < max(candle.open, candle.close) \
                or candle.low > min(candle.open, candle.close) \
                or candle.high < candle.low:
            raise QuantResearchError("candle OHLC values are inconsistent")
        if previous is not None and candle.ts <= previous:
            raise QuantResearchError(
                "candles must be strictly ascending by timestamp")
        previous = candle.ts
    return rows


def _is_ms_ts(ts: int) -> bool:
    return ts > 10 ** 11


def _ts_datetime(ts: int) -> datetime:
    if _is_ms_ts(ts):
        return datetime.fromtimestamp(ts / 1000, tz=timezone.utc)
    return _SYNTHETIC_BASE + timedelta(hours=ts)


# ------------------------------------------------------- resample / align
def resample_candles(candles: Sequence[Candle], source_bar: str,
                     target_bar: str, *,
                     drop_incomplete: bool = True) -> list[Candle]:
    """Aggregate candles into a coarser timeframe (e.g. 1H -> 4H/1D).

    Buckets are aligned to epoch boundaries (UTC days for 1D).
    Incomplete buckets (fewer source candles than the ratio, e.g. the
    still-forming tail or a data gap) are dropped by default so
    backtests never repaint on a partial bar.
    """
    if source_bar not in BAR_MINUTES or target_bar not in BAR_MINUTES:
        raise QuantResearchError(
            f"bar must be one of {sorted(BAR_MINUTES)}")
    source_min = BAR_MINUTES[source_bar]
    target_min = BAR_MINUTES[target_bar]
    if target_min <= source_min or target_min % source_min:
        raise QuantResearchError(
            "target bar must be an integer multiple of source bar")
    ratio = target_min // source_min
    rows = _validate_candles(candles, minimum=1)
    bucket_ms = target_min * 60_000
    buckets: dict[int, list[Candle]] = {}
    for candle in rows:
        if _is_ms_ts(candle.ts):
            start = candle.ts - candle.ts % bucket_ms
        else:  # synthetic hourly index
            step_hours = target_min / 60.0
            if step_hours < 1 or step_hours != int(step_hours):
                raise QuantResearchError(
                    "synthetic hourly candles only resample to 4H/1D")
            start = int(candle.ts // step_hours * step_hours)
        buckets.setdefault(start, []).append(candle)
    out: list[Candle] = []
    for start in sorted(buckets):
        group = buckets[start]
        if drop_incomplete and len(group) < ratio:
            continue
        out.append(Candle(
            ts=start,
            open=group[0].open,
            high=max(c.high for c in group),
            low=min(c.low for c in group),
            close=group[-1].close))
    return out


def multi_timeframe(candles: Sequence[Candle], source_bar: str,
                    targets: Sequence[str]) -> dict[str, list[Candle]]:
    """Resample one series into several timeframes at once."""
    result: dict[str, list[Candle]] = {}
    for target in targets:
        result[target] = resample_candles(candles, source_bar, target)
    return result


def align_candles(series: Mapping[str, Sequence[Candle]]
                  ) -> dict[str, list[Candle]]:
    """Inner-join several series on common timestamps.

    Assets with gaps lose the unmatched bars on every series, so a
    portfolio step always prices all assets at the same instant.
    """
    if not series:
        raise QuantResearchError("at least one series is required")
    if len(series) > MAX_ASSETS:
        raise QuantResearchError(f"asset count exceeds {MAX_ASSETS}")
    validated = {name: _validate_candles(rows)
                 for name, rows in series.items()}
    common: set[int] | None = None
    for rows in validated.values():
        stamps = {c.ts for c in rows}
        common = stamps if common is None else common & stamps
    if not common or len(common) < 2:
        raise QuantResearchError(
            "series share fewer than 2 common timestamps")
    return {name: [c for c in rows if c.ts in common]
            for name, rows in validated.items()}


# ---------------------------------------------------------- position sizing
def log_returns(closes: Sequence[float]) -> list[float]:
    values = [_finite(v, "close") for v in closes]
    if any(v <= 0 for v in values):
        raise QuantResearchError("closes must be positive")
    return [math.log(values[i] / values[i - 1])
            for i in range(1, len(values))]


def realized_volatility(closes: Sequence[float], *,
                        periods_per_year: float = 8760.0) -> float:
    """Annualized stdev of log returns over the supplied window."""
    periods = _finite(periods_per_year, "periods_per_year")
    if periods <= 0:
        raise QuantResearchError("periods_per_year must be positive")
    returns = log_returns(closes)
    if len(returns) < 2:
        raise QuantResearchError("at least 3 closes are required")
    return statistics.stdev(returns) * math.sqrt(periods)


def volatility_target_weight(target_vol: float, realized_vol: float, *,
                             max_weight: float = 1.0) -> float:
    """Exposure weight so portfolio vol tracks ``target_vol``.

    ``weight = clamp(target / realized, 0, max_weight)``; never
    leverages past ``max_weight`` when realized vol is tiny.
    """
    target = _finite(target_vol, "target_vol")
    realized = _finite(realized_vol, "realized_vol")
    cap = _finite(max_weight, "max_weight")
    if target <= 0 or cap <= 0:
        raise QuantResearchError("target_vol/max_weight must be positive")
    if realized <= 0:
        raise QuantResearchError("realized_vol must be positive")
    return min(cap, target / realized)


def kelly_fraction(win_rate: float, avg_win: float, avg_loss: float, *,
                   fraction: float = 0.5, cap: float = 0.25) -> float:
    """Capped fractional Kelly: f = p - (1-p)/b, b = avg_win/avg_loss.

    Negative-edge inputs size to zero; the result never exceeds
    ``cap`` regardless of how good the inputs look.
    """
    p = _finite(win_rate, "win_rate")
    win = _finite(avg_win, "avg_win")
    loss = _finite(avg_loss, "avg_loss")
    frac = _finite(fraction, "fraction")
    limit = _finite(cap, "cap")
    if not 0.0 <= p <= 1.0:
        raise QuantResearchError("win_rate must be within 0..1")
    if win <= 0 or loss <= 0:
        raise QuantResearchError("avg_win/avg_loss must be positive")
    if not 0 < frac <= 1 or not 0 < limit <= 1:
        raise QuantResearchError("fraction/cap must be within (0, 1]")
    full = p - (1.0 - p) / (win / loss)
    if full <= 0:
        return 0.0
    return min(limit, full * frac)


def equal_weights(symbols: Sequence[str]) -> dict[str, float]:
    names = list(symbols)
    if not names:
        raise QuantResearchError("at least one symbol is required")
    return {name: 1.0 / len(names) for name in names}


def risk_parity_weights(volatilities: Mapping[str, float]
                        ) -> dict[str, float]:
    """Inverse-volatility weights (equal risk contribution approx.)."""
    if not volatilities:
        raise QuantResearchError("at least one asset is required")
    inverse: dict[str, float] = {}
    for name, vol in volatilities.items():
        value = _finite(vol, f"volatility[{name}]")
        if value <= 0:
            raise QuantResearchError("volatilities must be positive")
        inverse[name] = 1.0 / value
    total = sum(inverse.values())
    return {name: value / total for name, value in inverse.items()}


# ------------------------------------------------------------ report pieces
def monthly_returns(points: Sequence[Mapping[str, Any]]
                    ) -> list[dict[str, Any]]:
    """Calendar-month returns from equity points (ts + equity)."""
    rows = list(points)
    if len(rows) < 2:
        return []
    by_month: dict[str, dict[str, Any]] = {}
    previous_equity: float | None = None
    for point in rows:
        equity = _finite(point["equity"], "equity")
        if equity <= 0:
            raise QuantResearchError("equity must be positive")
        moment = _ts_datetime(int(point["ts"]))
        key = f"{moment.year:04d}-{moment.month:02d}"
        entry = by_month.get(key)
        if entry is None:
            entry = by_month[key] = {
                "month": key,
                "start_equity": previous_equity
                if previous_equity is not None else equity,
                "end_equity": equity,
                "points": 0,
            }
        entry["end_equity"] = equity
        entry["points"] += 1
        previous_equity = equity
    out = []
    for key in sorted(by_month):
        entry = by_month[key]
        start, end = entry["start_equity"], entry["end_equity"]
        out.append({
            "month": key,
            "return_pct": round((end / start - 1) * 100, 4),
            "start_equity": round(start, 4),
            "end_equity": round(end, 4),
            "points": entry["points"],
        })
    return out


def rolling_sharpe(equities: Sequence[float], *, window: int = 168,
                   periods_per_year: float = 8760.0) -> list[float | None]:
    """Annualized Sharpe over each trailing ``window`` of returns."""
    if window < 2:
        raise QuantResearchError("window must be >= 2")
    periods = _finite(periods_per_year, "periods_per_year")
    if periods <= 0:
        raise QuantResearchError("periods_per_year must be positive")
    values = [_finite(v, "equity") for v in equities]
    if any(v <= 0 for v in values):
        raise QuantResearchError("equities must be positive")
    returns = [math.log(values[i] / values[i - 1])
               for i in range(1, len(values))]
    out: list[float | None] = [None] * len(values)
    for end in range(window, len(returns) + 1):
        sample = returns[end - window:end]
        deviation = statistics.stdev(sample)
        if deviation == 0:
            out[end] = 0.0
        else:
            out[end] = round(
                statistics.fmean(sample) / deviation
                * math.sqrt(periods), 4)
    return out


def correlation_matrix(series: Mapping[str, Sequence[float]]
                       ) -> dict[str, dict[str, float | None]]:
    """Pearson correlation of log returns between aligned close series."""
    if not series:
        raise QuantResearchError("at least one series is required")
    returns = {name: log_returns(closes)
               for name, closes in series.items()}
    lengths = {len(values) for values in returns.values()}
    if len(lengths) != 1 or lengths.pop() < 2:
        raise QuantResearchError(
            "series must share the same length (>= 3 closes)")
    matrix: dict[str, dict[str, float | None]] = {}
    for left, left_returns in returns.items():
        row: dict[str, float | None] = {}
        for right, right_returns in returns.items():
            if left == right:
                row[right] = 1.0
                continue
            left_dev = statistics.stdev(left_returns)
            right_dev = statistics.stdev(right_returns)
            if left_dev == 0 or right_dev == 0:
                row[right] = None
                continue
            covariance = statistics.covariance(
                left_returns, right_returns)
            row[right] = round(
                max(-1.0, min(1.0, covariance / (left_dev * right_dev))),
                4)
        matrix[left] = row
    return matrix


# --------------------------------------------------------- portfolio engine
def run_portfolio_backtest(
        series: Mapping[str, Sequence[Candle]], *,
        weighting: str = "equal",
        rebalance_every: int = 24,
        vol_lookback: int = 48,
        target_vol: float | None = None,
        kelly_cap: float | None = None,
        drawdown_breaker_pct: float | None = None,
        initial_cash: float = 10_000.0,
        fee_rate: float = 0.0005,
        slippage_bps: float = 2.0,
        periods_per_year: float = 8760.0) -> dict[str, Any]:
    """Long-only multi-asset weight portfolio, simulated locally.

    Weights are set at each rebalance from trailing data only:
    equal weight, or inverse-volatility risk parity over
    ``vol_lookback`` closes.  ``target_vol`` scales gross exposure
    (remainder stays in cash, never levered), ``kelly_cap`` caps any
    single asset weight, and ``drawdown_breaker_pct`` liquidates to
    cash and halts permanently once peak-to-trough drawdown reaches
    the threshold.  Turnover pays fee + slippage.
    """
    if weighting not in ("equal", "risk_parity"):
        raise QuantResearchError(
            "weighting must be 'equal' or 'risk_parity'")
    if rebalance_every < 1 or vol_lookback < 3:
        raise QuantResearchError(
            "rebalance_every >= 1 and vol_lookback >= 3 required")
    cash0 = _finite(initial_cash, "initial_cash")
    if cash0 <= 0:
        raise QuantResearchError("initial_cash must be positive")
    fee = _finite(fee_rate, "fee_rate")
    slippage = _finite(slippage_bps, "slippage_bps") / 10_000.0
    if fee < 0 or slippage < 0 or fee + slippage >= 1:
        raise QuantResearchError("fee/slippage out of range")
    if target_vol is not None and _finite(target_vol, "target_vol") <= 0:
        raise QuantResearchError("target_vol must be positive")
    if kelly_cap is not None \
            and not 0 < _finite(kelly_cap, "kelly_cap") <= 1:
        raise QuantResearchError("kelly_cap must be within (0, 1]")
    if drawdown_breaker_pct is not None and not 0 < _finite(
            drawdown_breaker_pct, "drawdown_breaker_pct") < 100:
        raise QuantResearchError(
            "drawdown_breaker_pct must be within (0, 100)")

    aligned = align_candles(series)
    symbols = sorted(aligned)
    closes = {name: [c.close for c in aligned[name]] for name in symbols}
    stamps = [c.ts for c in aligned[symbols[0]]]
    bars = len(stamps)

    def target_weights(index: int) -> dict[str, float]:
        # Trailing window ending at the previous bar: no lookahead.
        if weighting == "equal" or index < vol_lookback:
            weights = equal_weights(symbols)
        else:
            vols = {}
            for name in symbols:
                window = closes[name][index - vol_lookback:index]
                try:
                    vols[name] = realized_volatility(
                        window, periods_per_year=periods_per_year)
                except QuantResearchError:
                    vols[name] = 0.0
            if any(vol <= 0 for vol in vols.values()):
                weights = equal_weights(symbols)
            else:
                weights = risk_parity_weights(vols)
        if kelly_cap is not None:
            weights = {name: min(weight, kelly_cap)
                       for name, weight in weights.items()}
        if target_vol is not None and index >= vol_lookback:
            # Portfolio vol approximated by the weight-averaged asset
            # vol (conservative: ignores diversification benefit).
            asset_vols = []
            for name in symbols:
                window = closes[name][index - vol_lookback:index]
                try:
                    asset_vols.append(realized_volatility(
                        window, periods_per_year=periods_per_year))
                except QuantResearchError:
                    asset_vols.append(0.0)
            gross = sum(weights.values())
            if gross > 0 and any(vol > 0 for vol in asset_vols):
                portfolio_vol = sum(
                    weights[name] * vol
                    for name, vol in zip(symbols, asset_vols)) / gross
                if portfolio_vol > 0:
                    scale = volatility_target_weight(
                        target_vol, portfolio_vol, max_weight=1.0)
                    weights = {name: weight * scale
                               for name, weight in weights.items()}
        return weights

    equity = cash0
    weights = {name: 0.0 for name in symbols}
    peak = equity
    max_drawdown = 0.0
    fees_paid = 0.0
    rebalances = 0
    halted = False
    breaker_events: list[dict[str, Any]] = []
    points: list[dict[str, Any]] = []

    for index in range(bars):
        if index > 0 and not halted:
            bar_return = sum(
                weights[name]
                * (closes[name][index] / closes[name][index - 1] - 1)
                for name in symbols)
            equity *= 1 + bar_return
        peak = max(peak, equity)
        drawdown = (peak - equity) / peak if peak > 0 else 0.0
        max_drawdown = max(max_drawdown, drawdown)

        if not halted and drawdown_breaker_pct is not None \
                and drawdown * 100 >= drawdown_breaker_pct:
            turnover = sum(weights.values())
            cost = equity * turnover * (fee + slippage)
            equity -= cost
            fees_paid += cost
            weights = {name: 0.0 for name in symbols}
            halted = True
            breaker_events.append({
                "index": index, "ts": stamps[index],
                "drawdown_pct": round(drawdown * 100, 4),
                "equity": round(equity, 4),
                "action": "liquidated_to_cash_and_halted",
            })
        elif not halted and index % rebalance_every == 0 \
                and index < bars - 1:
            desired = target_weights(index)
            turnover = sum(abs(desired[name] - weights[name])
                           for name in symbols)
            if turnover > 1e-12:
                cost = equity * turnover * (fee + slippage)
                equity -= cost
                fees_paid += cost
                rebalances += 1
            weights = desired

        points.append({
            "index": index,
            "ts": stamps[index],
            "equity": round(equity, 4),
            "drawdown_pct": round(drawdown * 100, 4),
            "gross_exposure": round(sum(weights.values()), 4),
            "weights": {name: round(weights[name], 4)
                        for name in symbols},
            "halted": halted,
        })

    equities = [point["equity"] for point in points]
    returns = log_returns(equities) if len(equities) >= 2 else []
    sharpe = 0.0
    if len(returns) >= 2 and statistics.stdev(returns) > 0:
        sharpe = round(statistics.fmean(returns)
                       / statistics.stdev(returns)
                       * math.sqrt(periods_per_year), 4)
    rolling = rolling_sharpe(
        equities, window=min(168, max(2, len(equities) // 4)),
        periods_per_year=periods_per_year) if len(equities) >= 8 else []
    return {
        "simulated": True,
        "disclaimer": DISCLAIMER,
        "symbols": symbols,
        "weighting": weighting,
        "bars": bars,
        "initial_cash": cash0,
        "final_equity": round(equity, 4),
        "total_return_pct": round((equity / cash0 - 1) * 100, 4),
        "max_drawdown_pct": round(max_drawdown * 100, 4),
        "sharpe": sharpe,
        "fees_paid": round(fees_paid, 4),
        "rebalances": rebalances,
        "halted": halted,
        "breaker_events": breaker_events,
        "target_vol": target_vol,
        "kelly_cap": kelly_cap,
        "drawdown_breaker_pct": drawdown_breaker_pct,
        "asset_buy_hold_pct": {
            name: round((closes[name][-1] / closes[name][0] - 1) * 100, 4)
            for name in symbols},
        "monthly_returns": monthly_returns(points),
        "rolling_sharpe": rolling,
        "correlation": correlation_matrix(closes),
        "points": points,
    }
