"""Paper-trading lab deepening: replay dashboard, robustness, drills.

v0.9 first round (simulation only, offline, zero cost):

* a deterministic *replay dashboard* over caller-supplied local candles
  (play/pause/step/seek state machine, frame snapshots, equity/price
  sparklines, drawdown / daily-loss / margin alerts) -- "live" here
  means candle-by-candle playback of offline data, never a market
  feed, a timer thread or a network connection;
* a *parameter robustness scan* that perturbs each strategy parameter
  one at a time around a base spec (plus fee/slippage cost stress)
  and reports whether performance sits on a plateau or a spike;
* a *circuit-breaker drill* that exercises the paper account's
  daily-loss breaker, kill switch, pending-order blocking, next-day
  reset and liquidation guard on synthetic price paths and reports
  PASS/FAIL per scenario with evidence.

Isolation: no network code, no credentials, no OKX import, no real
order path, no file kill-switch writes (drills use the in-memory
switch only).  Everything is historical/synthetic simulation and is
not investment advice; a robust-looking neighbourhood does not make
a strategy live-ready.
"""
from __future__ import annotations

import math
import statistics
from dataclasses import replace
from typing import Any, Mapping, Sequence

from xg_platform.paper_trading import (
    Candle, PaperAccount, RiskLimits, RiskRejectedError,
    is_valid_symbol)
from xg_platform.strategy_lab import (
    DISCLAIMER, PaperReplaySession, StrategyLabError, StrategySpec,
    _validate_candles, replay_strategy)

__all__ = [
    "PaperLabError", "ReplayDashboardSession", "build_replay_dashboard",
    "run_robustness_scan", "run_circuit_breaker_drill",
]

MAX_DASHBOARD_FRAMES = 200
MAX_PERTURBATIONS = 8
MAX_COST_MULTIPLIERS = 4
# Total candle-runs across one robustness scan (base + neighbours +
# cost stress).  Bounds CPU the way the R4 audit bounded quant inputs.
MAX_ROBUSTNESS_WORK = 1_000_000
PLAYBACK_SPEEDS = (0.25, 0.5, 1.0, 2.0, 4.0, 8.0)
_SPARK = "▁▂▃▄▅▆▇█"


class PaperLabError(StrategyLabError):
    """Invalid paper-lab input (subclass so existing CLI handling works)."""


def _finite(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise PaperLabError(f"{name} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise PaperLabError(f"{name} must be a finite number") from None
    if not math.isfinite(number):
        raise PaperLabError(f"{name} must be a finite number")
    return number


def _positive(value: Any, name: str) -> float:
    number = _finite(value, name)
    if number <= 0:
        raise PaperLabError(f"{name} must be positive")
    return number


def _int_in(value: Any, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise PaperLabError(f"{name} must be an integer")
    if not low <= value <= high:
        raise PaperLabError(f"{name} must be between {low} and {high}")
    return value


def _validated(candles: Sequence[Candle], *, minimum: int) -> list[Candle]:
    try:
        return _validate_candles(candles, minimum=minimum)
    except StrategyLabError as exc:
        raise PaperLabError(str(exc)) from None


def _sparkline(values: Sequence[float], *, width: int = 60) -> str:
    """Downsampled unicode sparkline; flat series render mid-height.

    Index-based sampling: O(width), never materializes the whole
    series (snapshot stays O(1) on a 100k-candle replay).  Values are
    assumed finite -- callers fence equity overflow before rendering.
    """
    count = len(values)
    if not count:
        return ""
    if count > width:
        step = count / width
        rows = [float(values[min(count - 1, int(i * step))])
                for i in range(width)]
    else:
        rows = [float(v) for v in values]
    low, high = min(rows), max(rows)
    if high <= low:
        return _SPARK[3] * len(rows)
    return "".join(
        _SPARK[min(7, int((v - low) / (high - low) * 8))] for v in rows)


# ---------------------------------------------------------- replay dashboard
class ReplayDashboardSession:
    """Deterministic offline playback over one paper replay.

    Playback state (playing/speed) is pure bookkeeping for a UI: no
    thread, timer or feed advances it.  ``tick()`` advances by
    ``frame_every * speed`` candles while playing; ``step_once()``
    always advances exactly one candle; ``seek()`` rebuilds the
    underlying replay when moving backwards (same candles + strategy
    => identical points, so seeking is exact, never interpolated).
    """

    def __init__(self, spec: StrategySpec, candles: Sequence[Candle], *,
                 initial_cash: float = 10_000.0,
                 limits: RiskLimits | None = None,
                 warmup_candles: Sequence[Candle] = (),
                 periods_per_year: float = 8760.0,
                 frame_every: int = 10,
                 drawdown_warn_pct: float = 5.0,
                 daily_loss_warn_ratio: float = 0.8):
        if not isinstance(spec, StrategySpec):
            raise PaperLabError("spec must be a StrategySpec")
        if limits is not None and not isinstance(limits, RiskLimits):
            raise PaperLabError("limits must be RiskLimits")
        self.spec = spec
        # tuple: caller cannot mutate the playback input mid-run.
        self.candles = tuple(_validated(candles, minimum=1))
        if isinstance(warmup_candles, (str, bytes)) \
                or warmup_candles is None:
            raise PaperLabError("warmup_candles must be Candle rows")
        self.warmup_candles = tuple(warmup_candles)
        self.initial_cash = _positive(initial_cash, "initial_cash")
        if self.initial_cash > 1e15:
            raise PaperLabError("initial_cash must be <= 1e15")
        self.limits = limits
        self.periods_per_year = _positive(
            periods_per_year, "periods_per_year")
        if self.periods_per_year > 1e7:
            raise PaperLabError("periods_per_year must be <= 1e7")
        self.frame_every = _int_in(frame_every, "frame_every", 1, 10_000)
        self.drawdown_warn_pct = _positive(
            drawdown_warn_pct, "drawdown_warn_pct")
        if self.drawdown_warn_pct > 100:
            raise PaperLabError("drawdown_warn_pct must be <= 100")
        ratio = _finite(daily_loss_warn_ratio, "daily_loss_warn_ratio")
        if not 0 < ratio <= 1:
            raise PaperLabError(
                "daily_loss_warn_ratio must be in (0, 1]")
        self.daily_loss_warn_ratio = ratio
        self.playing = False
        self.speed = 1.0
        # Incremental snapshot statistics (R7): prefix series appended
        # per new point so snapshot() is O(1)/O(width), not O(index).
        # _equities includes initial_cash at position 0.
        self._equities: list[float] = [self.initial_cash]
        self._closes: list[float] = []
        self._fills_prefix: list[int] = []
        self._peak_prefix: list[float] = []
        self._stats_len = 0
        self._final_accounted = False
        # Cached: to_dict() re-validates params + rebuilds a strategy
        # instance; snapshot() must stay cheap per frame.
        self._strategy_dict = spec.to_dict()
        self._session = self._new_session()

    def _new_session(self) -> PaperReplaySession:
        try:
            return PaperReplaySession(
                self.spec, self.candles,
                initial_cash=self.initial_cash,
                limits=self.limits,
                warmup_candles=self.warmup_candles,
                periods_per_year=self.periods_per_year)
        except PaperLabError:
            raise
        except StrategyLabError as exc:
            raise PaperLabError(str(exc)) from None

    def _step_guarded(self) -> dict[str, Any] | None:
        try:
            return self._session.step()
        except PaperLabError:
            raise
        except StrategyLabError as exc:
            # e.g. equity overflow -> PaperLabError at this layer.
            raise PaperLabError(str(exc)) from None

    def _sync_stats(self) -> None:
        points = self._session.points
        count = len(points)
        if count < self._stats_len:
            # Seek/reset rebuilt the session: truncate prefix series.
            del self._equities[count + 1:]
            del self._closes[count:]
            del self._fills_prefix[count:]
            del self._peak_prefix[count:]
            self._stats_len = count
            self._final_accounted = False
        while self._stats_len < count:
            point = points[self._stats_len]
            equity = float(point["equity"])
            self._equities.append(equity)
            self._closes.append(float(point["close"]))
            self._fills_prefix.append(
                (self._fills_prefix[-1] if self._fills_prefix else 0)
                + int(point["fills"]))
            self._peak_prefix.append(max(
                self._peak_prefix[-1] if self._peak_prefix
                else self.initial_cash, equity))
            if point.get("final_close"):
                self._final_accounted = True
            self._stats_len += 1
        if count and not self._final_accounted \
                and points[-1].get("final_close"):
            # finish() amended the last point in place (post-close
            # equity, +1 fill) after stats were already synced.
            equity = float(points[-1]["equity"])
            self._equities[-1] = equity
            self._fills_prefix[-1] += 1
            previous_peak = self._peak_prefix[-2] \
                if len(self._peak_prefix) > 1 else self.initial_cash
            self._peak_prefix[-1] = max(previous_peak, equity)
            self._final_accounted = True

    # -- playback controls ------------------------------------------------
    @property
    def index(self) -> int:
        """Candles processed so far (0..total)."""
        return self._session.index

    @property
    def total(self) -> int:
        return len(self.candles)

    @property
    def done(self) -> bool:
        return self._session.done

    def play(self) -> dict[str, Any]:
        if not self.done:
            self.playing = True
        return self.snapshot()

    def pause(self) -> dict[str, Any]:
        self.playing = False
        return self.snapshot()

    def set_speed(self, speed: float) -> dict[str, Any]:
        value = _finite(speed, "speed")
        if value not in PLAYBACK_SPEEDS:
            raise PaperLabError(
                f"speed must be one of {list(PLAYBACK_SPEEDS)}")
        self.speed = value
        return self.snapshot()

    def step_once(self) -> dict[str, Any]:
        self.playing = False
        self._step_guarded()
        return self.snapshot()

    def advance(self, candles: int = 1) -> dict[str, Any]:
        count = _int_in(candles, "candles", 1, 100_000)
        for _ in range(count):
            if self._step_guarded() is None:
                break
        if self.done:
            self.playing = False
        return self.snapshot()

    def tick(self) -> dict[str, Any]:
        """One UI timer tick: advance only while playing."""
        if self.playing and not self.done:
            step = max(1, round(self.frame_every * self.speed))
            return self.advance(step)
        return self.snapshot()

    def seek(self, index: int) -> dict[str, Any]:
        target = _int_in(index, "index", 0, self.total)
        if target < self.index:
            self._session = self._new_session()
        while self.index < target:
            before = self.index
            if self._step_guarded() is None or self.index <= before:
                raise PaperLabError(
                    "seek made no progress; replay state inconsistent")
        if self.done:
            self.playing = False
        return self.snapshot()

    def reset(self) -> dict[str, Any]:
        self._session = self._new_session()
        self.playing = False
        return self.snapshot()

    def finish(self) -> dict[str, Any]:
        """Run to the end and return replay result + final snapshot."""
        while not self.done:
            before = self.index
            if self._step_guarded() is None or self.index <= before:
                raise PaperLabError(
                    "finish made no progress; replay state inconsistent")
        self.playing = False
        try:
            result = self._session.result()
        except PaperLabError:
            raise
        except StrategyLabError as exc:
            raise PaperLabError(str(exc)) from None
        return {"result": result, "snapshot": self.snapshot()}

    # -- snapshot ----------------------------------------------------------
    def _alerts(self, point: Mapping[str, Any] | None) -> list[dict[str, Any]]:
        alerts: list[dict[str, Any]] = []
        account = self._session.account
        if point is not None and float(point["drawdown_pct"]) \
                >= self.drawdown_warn_pct:
            alerts.append({
                "level": "warn", "code": "drawdown",
                "message": f"当前回撤 {float(point['drawdown_pct']):.2f}% "
                           f"达到告警线 {self.drawdown_warn_pct:.2f}%"})
        daily_loss = account.daily_loss()
        limit = account.limits.max_daily_loss
        if account.circuit_open():
            alerts.append({
                "level": "critical", "code": "circuit_open",
                "message": f"日亏熔断已触发（{daily_loss:.2f} >= "
                           f"{limit:.2f}），只允许减仓/平仓"})
        elif daily_loss >= limit * self.daily_loss_warn_ratio:
            alerts.append({
                "level": "warn", "code": "daily_loss_near_limit",
                "message": f"日亏 {daily_loss:.2f} 接近熔断线 "
                           f"{limit:.2f}"})
        if account.kill_active():
            alerts.append({
                "level": "critical", "code": "kill_switch",
                "message": "kill switch 已 engaged，新开仓被拦截"})
        equity = account.equity()
        if equity > 0:
            margin_ratio = account.used_margin() / equity
            if margin_ratio >= 0.8:
                alerts.append({
                    "level": "critical", "code": "margin_high",
                    "message": f"保证金占用 {margin_ratio * 100:.1f}% "
                               "权益，强平距离很近"})
            elif margin_ratio >= 0.5:
                alerts.append({
                    "level": "warn", "code": "margin_elevated",
                    "message": f"保证金占用 {margin_ratio * 100:.1f}% 权益"})
        if point is not None and point.get("risk_rejected"):
            alerts.append({
                "level": "warn", "code": "risk_rejected",
                "message": "本根 K 线信号被风控拒绝，未执行"})
        return alerts

    def snapshot(self) -> dict[str, Any]:
        session = self._session
        account = session.account
        points = session.points
        point = points[-1] if points else None
        equity = account.equity()
        if not math.isfinite(equity):
            raise PaperLabError("equity overflow in snapshot")
        self._sync_stats()
        peak = self._peak_prefix[-1] if self._peak_prefix \
            else self.initial_cash
        # The last frame before finish() still holds the open
        # position; label it so it is never read as post-close.
        pre_final_close = self.done \
            and not session.final_close_applied
        current = dict(point) if point else None
        if current is not None:
            current["pre_final_close"] = pre_final_close
        return {
            "simulated": True,
            "offline": True,
            "disclaimer": DISCLAIMER,
            "strategy": {**self._strategy_dict,
                         "params": dict(
                             self._strategy_dict["params"])},
            "symbol": self.spec.symbol,
            "playback": {
                "playing": self.playing,
                "speed": self.speed,
                "speeds": list(PLAYBACK_SPEEDS),
                "frame_every": self.frame_every,
                "index": self.index,
                "total": self.total,
                "progress_pct": round(self.index / self.total * 100, 2),
                "done": self.done,
            },
            "current": current,
            "pre_final_close": pre_final_close,
            "equity": round(equity, 4),
            "return_pct": round(
                (equity / self.initial_cash - 1) * 100, 4),
            "peak_equity": round(peak, 4),
            "drawdown_pct": round(
                float(point["drawdown_pct"]) if point else 0.0, 4),
            "position_side": point["position_side"] if point else "flat",
            "position_qty": point["position_qty"] if point else 0.0,
            "unrealized_pnl": point["unrealized_pnl"] if point else 0.0,
            "realized_pnl": round(account.realized_pnl, 4),
            "fees_paid": round(account.fees_paid, 4),
            "used_margin": round(account.used_margin(), 4),
            "total_notional": round(account.total_notional(), 4),
            "exposure_pct": round(
                session.exposure_candles / len(points) * 100, 2)
            if points else 0.0,
            "fills": self._fills_prefix[-1]
            if self._fills_prefix else 0,
            "risk_rejections": session.risk_rejections,
            "daily_loss": round(account.daily_loss(), 4),
            "daily_loss_limit": account.limits.max_daily_loss,
            "circuit_open": account.circuit_open(),
            "kill_active": account.kill_active(),
            "alerts": self._alerts(point),
            "equity_sparkline": _sparkline(self._equities),
            "price_sparkline": _sparkline(self._closes),
            "recent_points": [dict(p) for p in points[-5:]],
        }


def build_replay_dashboard(spec: StrategySpec,
                           candles: Sequence[Candle], *,
                           initial_cash: float = 10_000.0,
                           limits: RiskLimits | None = None,
                           warmup_candles: Sequence[Candle] = (),
                           periods_per_year: float = 8760.0,
                           frame_every: int = 10,
                           max_frames: int = MAX_DASHBOARD_FRAMES,
                           drawdown_warn_pct: float = 5.0,
                           daily_loss_warn_ratio: float = 0.8
                           ) -> dict[str, Any]:
    """Full offline playback: bounded frame snapshots + final summary."""
    rows = _validated(candles, minimum=1)
    frame_every = _int_in(frame_every, "frame_every", 1, 10_000)
    max_frames = _int_in(max_frames, "max_frames", 1, MAX_DASHBOARD_FRAMES)
    # Cap frame count regardless of the requested stride (bounded output).
    stride = max(frame_every, math.ceil(len(rows) / max_frames))
    dashboard = ReplayDashboardSession(
        spec, rows, initial_cash=initial_cash, limits=limits,
        warmup_candles=warmup_candles, periods_per_year=periods_per_year,
        frame_every=stride, drawdown_warn_pct=drawdown_warn_pct,
        daily_loss_warn_ratio=daily_loss_warn_ratio)
    frames: list[dict[str, Any]] = []
    alert_counts: dict[str, int] = {}
    alert_first_index: dict[str, int] = {}
    while not dashboard.done:
        dashboard.advance(stride)
        snap = dashboard.snapshot()
        # Frames stay compact: sparklines/recent tail live on the
        # final snapshot, not repeated per frame.
        frame = {k: v for k, v in snap.items()
                 if k not in ("equity_sparkline", "price_sparkline",
                              "recent_points", "strategy", "disclaimer")}
        frames.append(frame)
        for alert in snap["alerts"]:
            code = str(alert["code"])
            alert_counts[code] = alert_counts.get(code, 0) + 1
            alert_first_index.setdefault(code, dashboard.index)
    finished = dashboard.finish()
    result = finished["result"]
    return {
        "simulated": True,
        "offline": True,
        "disclaimer": DISCLAIMER,
        "mode": "offline_deterministic_playback",
        "note": "离线数据逐根回放仪表；非实时行情、非实盘、非投资建议。",
        "strategy": spec.to_dict(),
        "symbol": spec.symbol,
        "candles": len(rows),
        "frame_every": stride,
        "frame_count": len(frames),
        # Frames are pre-final-close (position still open at the
        # last candle); final_snapshot/scorecard are post-close.
        "final_frame_pre_final_close": bool(
            frames and frames[-1].get("pre_final_close")),
        "frames": frames,
        "final_snapshot": finished["snapshot"],
        "scorecard": result["scorecard"],
        "risk_report": result["risk_report"],
        "alert_timeline": [
            {"code": code, "frames": alert_counts[code],
             "first_index": alert_first_index[code]}
            for code in sorted(alert_counts)],
    }


# ------------------------------------------------------- robustness scan
def _metrics(card: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "score": card["score"], "grade": card["grade"],
        "total_return_pct": card["total_return_pct"],
        "max_drawdown_pct": card["max_drawdown_pct"],
        "sharpe": card["sharpe"], "trades": card["trades"],
        "win_rate_pct": card["win_rate_pct"],
        "fees_paid": card["fees_paid"],
        "risk_rejections": card["risk_rejections"],
    }


def _quartiles(values: list[float]) -> tuple[float, float]:
    if len(values) < 2:
        only = values[0] if values else 0.0
        return only, only
    q1, _median, q3 = statistics.quantiles(values, n=4, method="inclusive")
    return q1, q3


def run_robustness_scan(spec: StrategySpec, candles: Sequence[Candle], *,
                        perturbations: Sequence[float] = (-0.2, -0.1, 0.1, 0.2),
                        cost_multipliers: Sequence[float] = (2.0, 3.0),
                        initial_cash: float = 10_000.0,
                        limits: RiskLimits | None = None,
                        warmup_candles: Sequence[Candle] = (),
                        periods_per_year: float = 8760.0) -> dict[str, Any]:
    """One-at-a-time parameter neighbourhood + cost-stress robustness.

    Each neighbour changes exactly one parameter by a relative
    perturbation; invalid neighbours (domain checks, integer rounding
    back to the base value) are reported, never silently dropped or
    clamped into a different strategy.  The verdict describes the
    neighbourhood only -- it cannot certify the base parameters.
    """
    if not isinstance(spec, StrategySpec):
        raise PaperLabError("spec must be a StrategySpec")
    if limits is not None and not isinstance(limits, RiskLimits):
        raise PaperLabError("limits must be RiskLimits")
    if isinstance(perturbations, (str, bytes)) \
            or perturbations is None \
            or isinstance(cost_multipliers, (str, bytes)) \
            or cost_multipliers is None \
            or isinstance(warmup_candles, (str, bytes)) \
            or warmup_candles is None:
        raise PaperLabError(
            "perturbations/cost_multipliers/warmup must be sequences")
    try:
        perturbations = list(perturbations)
        cost_multipliers = list(cost_multipliers)
        warmup_candles = tuple(warmup_candles)
    except TypeError:
        raise PaperLabError(
            "perturbations/cost_multipliers/warmup must be sequences"
        ) from None
    rows = _validated(candles, minimum=30)
    base_params = spec.normalized_params()
    spec.create()  # validates qty/leverage/direction up front
    if len(perturbations) > MAX_PERTURBATIONS:
        raise PaperLabError(
            f"perturbations must contain 1..{MAX_PERTURBATIONS} values")
    fracs: list[float] = []
    for raw in perturbations:
        frac = _finite(raw, "perturbation")
        if frac == 0 or not -0.9 <= frac <= 2.0:
            raise PaperLabError(
                "perturbations must be non-zero and within [-0.9, 2.0]")
        if frac not in fracs:
            fracs.append(frac)
    if not 1 <= len(fracs) <= MAX_PERTURBATIONS:
        raise PaperLabError(
            f"perturbations must contain 1..{MAX_PERTURBATIONS} values")
    fracs.sort()
    if len(cost_multipliers) > MAX_COST_MULTIPLIERS:
        raise PaperLabError(
            f"cost_multipliers must contain at most "
            f"{MAX_COST_MULTIPLIERS} values")
    multipliers: list[float] = []
    for raw in cost_multipliers:
        mult = _finite(raw, "cost_multiplier")
        if not 1.0 < mult <= 10.0:
            raise PaperLabError("cost_multipliers must be within (1, 10]")
        if mult not in multipliers:
            multipliers.append(mult)
    if len(multipliers) > MAX_COST_MULTIPLIERS:
        raise PaperLabError(
            f"cost_multipliers must contain at most "
            f"{MAX_COST_MULTIPLIERS} values")
    multipliers.sort()
    planned_runs = 1 + len(base_params) * len(fracs) + len(multipliers)
    work = planned_runs * (len(rows) + len(warmup_candles))
    if work > MAX_ROBUSTNESS_WORK:
        raise PaperLabError(
            f"robustness scan work budget exceeded ({work} candle-runs "
            f"> {MAX_ROBUSTNESS_WORK}); reduce candles or perturbations")

    def run(candidate: StrategySpec,
            run_limits: RiskLimits | None) -> dict[str, Any]:
        try:
            result = replay_strategy(
                candidate, rows, initial_cash=initial_cash,
                limits=run_limits, warmup_candles=warmup_candles,
                periods_per_year=periods_per_year)
        except PaperLabError:
            raise
        except StrategyLabError as exc:
            raise PaperLabError(str(exc)) from None
        return _metrics(result["scorecard"])

    base_metrics = run(spec, limits)
    neighbours: list[dict[str, Any]] = []
    seen_values: set[tuple[str, float | int]] = set()
    for param in sorted(base_params):
        base_value = base_params[param]
        for frac in fracs:
            raw_value = float(base_value) * (1 + frac)
            if isinstance(base_value, int):
                value: float | int = int(round(raw_value))
            else:
                value = round(raw_value, 6)
            row: dict[str, Any] = {
                "dimension": "parameter", "param": param,
                "base_value": base_value, "value": value,
                "perturbation_pct": round(frac * 100, 2),
            }
            if value == base_value:
                neighbours.append({**row, "status": "skipped",
                                   "reason": "duplicate_after_rounding"})
                continue
            if (param, value) in seen_values:
                neighbours.append({**row, "status": "skipped",
                                   "reason": "duplicate_neighbour_value"})
                continue
            seen_values.add((param, value))
            candidate = replace(
                spec, params={**base_params, param: value})
            try:
                candidate.normalized_params()
                candidate.create()
            except (StrategyLabError, ValueError) as exc:
                neighbours.append({**row, "status": "invalid",
                                   "reason": str(exc)[:200]})
                continue
            neighbours.append({**row, "status": "ok",
                               "strategy_name": candidate.name,
                               "metrics": run(candidate, limits)})
    base_limits = limits or RiskLimits()
    for mult in multipliers:
        try:
            stressed = replace(
                base_limits,
                taker_fee_rate=base_limits.taker_fee_rate * mult,
                maker_fee_rate=base_limits.maker_fee_rate * mult,
                slippage_bps=base_limits.slippage_bps * mult)
        except ValueError as exc:
            raise PaperLabError(
                f"cost stress x{mult:g} exceeds valid fee/slippage "
                f"range: {exc}") from None
        neighbours.append({
            "dimension": "cost_stress", "param": None,
            "base_value": 1.0, "value": mult,
            "perturbation_pct": round((mult - 1) * 100, 2),
            "status": "ok", "strategy_name": spec.name,
            "metrics": run(spec, stressed)})

    ok = [r for r in neighbours if r["status"] == "ok"]
    param_ok = [r for r in ok if r["dimension"] == "parameter"]
    returns = [float(r["metrics"]["total_return_pct"]) for r in param_ok]
    scores = [float(r["metrics"]["score"]) for r in param_ok]
    drawdowns = [float(r["metrics"]["max_drawdown_pct"]) for r in param_ok]
    profitable = sum(1 for v in returns if v > 0)
    profitable_pct = (round(profitable / len(returns) * 100, 2)
                      if returns else 0.0)
    median_return = statistics.median(returns) if returns else 0.0
    median_score = statistics.median(scores) if scores else 0.0
    q1, q3 = _quartiles(returns)
    base_return = float(base_metrics["total_return_pct"])
    base_score = float(base_metrics["score"])
    base_dd = float(base_metrics["max_drawdown_pct"])
    worst_dd = max(drawdowns) if drawdowns else 0.0

    flags: list[str] = []
    if len(param_ok) < 4:
        verdict = "insufficient"
        flags.append("有效邻域样本少于 4 个，无法判断稳健性")
    elif profitable_pct >= 70 and median_score >= base_score - 10 \
            and worst_dd <= max(base_dd * 1.5, base_dd + 5):
        verdict = "robust"
    elif profitable_pct >= 50 and median_score >= base_score - 20:
        verdict = "watch"
    else:
        verdict = "fragile"
    if base_return <= 0 and verdict in ("robust", "watch"):
        # A non-profitable base can never be "robust": neighbours
        # looking fine does not rescue the base parameters.
        verdict = "watch"
        flags.append(
            "基准收益非正，稳健性判定上限为 watch"
            "（邻域表现不等于基准有效）")
    if base_return > 0 and median_return <= 0:
        flags.append("基准盈利但邻域收益中位数非正，疑似参数尖峰")
    elif base_return > median_return + max(5.0, abs(median_return) * 0.5):
        flags.append("基准收益显著高于邻域中位数，疑似参数尖峰")
    if returns and profitable_pct < 50:
        flags.append("邻域盈利占比低于 50%")
    if worst_dd > max(base_dd * 1.5, base_dd + 5):
        flags.append("邻域最差回撤显著放大")
    cost_rows = [r for r in ok if r["dimension"] == "cost_stress"]
    if cost_rows and base_return > 0 and all(
            float(r["metrics"]["total_return_pct"]) <= 0
            for r in cost_rows):
        flags.append("成本压力下全部转亏，收益对费用/滑点敏感")

    per_param: list[dict[str, Any]] = []
    for param in sorted(base_params):
        subset = [r for r in param_ok if r["param"] == param]
        sub_returns = [float(r["metrics"]["total_return_pct"])
                       for r in subset]
        per_param.append({
            "param": param, "base_value": base_params[param],
            "valid_neighbours": len(subset),
            "return_range_pct_points": round(
                max(sub_returns) - min(sub_returns), 4)
            if sub_returns else None,
            "median_return_pct": round(
                statistics.median(sub_returns), 4) if sub_returns else None,
            "worst_return_pct": round(min(sub_returns), 4)
            if sub_returns else None,
            "profitable_pct": round(
                sum(1 for v in sub_returns if v > 0)
                / len(sub_returns) * 100, 2) if sub_returns else None,
        })
    sensitive = [p for p in per_param
                 if p["return_range_pct_points"] is not None]
    most_sensitive = (max(
        sensitive, key=lambda p: p["return_range_pct_points"])["param"]
        if sensitive else None)

    return {
        "simulated": True,
        "offline": True,
        "disclaimer": DISCLAIMER,
        "note": "参数邻域稳健性仅描述历史模拟邻域，"
                "不能证明策略有效或可实盘；禁止据此挑参上实盘。",
        "strategy": spec.to_dict(),
        "candles": len(rows),
        "perturbations_pct": [round(f * 100, 2) for f in fracs],
        "cost_multipliers": multipliers,
        "base_metrics": base_metrics,
        "neighbours": neighbours,
        "summary": {
            "verdict": verdict,
            "valid_neighbours": len(param_ok),
            "skipped_neighbours": sum(
                1 for r in neighbours if r["status"] == "skipped"),
            "invalid_neighbours": sum(
                1 for r in neighbours if r["status"] == "invalid"),
            "median_return_pct": round(median_return, 4),
            "mean_return_pct": round(
                statistics.fmean(returns), 4) if returns else 0.0,
            "return_q1_pct": round(q1, 4),
            "return_q3_pct": round(q3, 4),
            "return_iqr_pct_points": round(q3 - q1, 4),
            "worst_return_pct": round(min(returns), 4) if returns else None,
            "best_return_pct": round(max(returns), 4) if returns else None,
            "median_score": round(median_score, 2),
            "score_retention": round(median_score / base_score, 4)
            if base_score > 0 else None,
            "profitable_pct": profitable_pct,
            "worst_drawdown_pct": round(worst_dd, 4),
            "most_sensitive_param": most_sensitive,
            "flags": flags,
        },
        "per_param": per_param,
    }


# ---------------------------------------------------- circuit-breaker drill
def _drill_account(*, initial_cash: float, max_daily_loss: float,
                   notional: float, leverage: float) -> PaperAccount:
    cap = max(10_000.0, notional * 2)
    return PaperAccount(initial_cash=initial_cash, limits=RiskLimits(
        max_order_notional=cap, max_total_notional=cap,
        max_daily_loss=max_daily_loss,
        max_leverage=max(20.0, leverage)))


def _rejected(account: PaperAccount, **order: Any) -> str | None:
    """Place an order expecting rejection; return the reason or None."""
    try:
        account.place_order(**order)
    except RiskRejectedError as exc:
        return str(exc)
    return None


def _scenario(name: str, title: str, checks: dict[str, bool],
              evidence: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": name, "title": title,
        "verdict": "PASS" if checks and all(checks.values()) else "FAIL",
        "checks": checks, "evidence": evidence,
    }


def run_circuit_breaker_drill(*, initial_cash: float = 10_000.0,
                              max_daily_loss: float = 500.0,
                              entry_price: float = 100.0,
                              qty: float = 50.0,
                              leverage: float = 2.0,
                              symbol: str = "BTC-USDT-SWAP"
                              ) -> dict[str, Any]:
    """Exercise paper risk controls on synthetic adverse price paths.

    Scenarios: daily-loss circuit (open blocked, close allowed), kill
    switch (block/release), pending opening order dropped at trigger
    while halted, next-day reset, liquidation guard.  Each verdict is
    computed from the account's actual behaviour -- a parameter set
    where liquidation fires before the daily-loss breaker honestly
    FAILs that scenario instead of being tuned away.
    """
    if not is_valid_symbol(symbol):
        raise PaperLabError(f"invalid symbol: {symbol!r:.64}")
    cash = _positive(initial_cash, "initial_cash")
    if cash > 1e15:
        raise PaperLabError("initial_cash must be <= 1e15")
    daily_limit = _positive(max_daily_loss, "max_daily_loss")
    if daily_limit > cash:
        raise PaperLabError("max_daily_loss must be <= initial_cash")
    entry = _positive(entry_price, "entry_price")
    if not 1e-12 <= entry <= 1e12:
        raise PaperLabError("entry_price magnitude out of range")
    quantity = _positive(qty, "qty")
    if quantity > 1e12:
        raise PaperLabError("qty must be <= 1e12")
    lev = _finite(leverage, "leverage")
    if not 1 <= lev <= 20:
        raise PaperLabError("leverage must be between 1 and 20")
    notional = quantity * entry
    if not math.isfinite(notional):
        raise PaperLabError("position notional overflow")
    if notional / lev > cash:
        raise PaperLabError(
            "position margin exceeds initial_cash; reduce qty/leverage")
    scenarios: list[dict[str, Any]] = []

    # 1) Daily-loss circuit: adverse drift until the breaker opens.
    account = _drill_account(initial_cash=cash, max_daily_loss=daily_limit,
                             notional=notional, leverage=lev)
    account.on_price(symbol, entry, day="drill-1")
    account.place_order(symbol=symbol, side="buy", qty=quantity,
                        leverage=lev)
    required_drop = daily_limit / quantity
    trigger_price: float | None = None
    liquidated_first = False
    for fraction in (0.25, 0.5, 0.75, 1.0, 1.1, 1.25):
        price = entry - required_drop * fraction
        if price <= 0:
            break
        account.on_price(symbol, price, day="drill-1")
        if any(a.get("event") == "liquidation" for a in account.audit):
            liquidated_first = True
            trigger_price = price
            break
        if account.circuit_open():
            trigger_price = price
            break
    circuit_open = account.circuit_open()
    open_reason = _rejected(account, symbol=symbol, side="buy",
                            qty=quantity / 10, leverage=lev) \
        if circuit_open and symbol in account.positions else None
    close_allowed = False
    if symbol in account.positions:
        try:
            account.place_order(symbol=symbol, side="sell", qty=quantity,
                                leverage=lev, reduce_only=True)
            close_allowed = symbol not in account.positions
        except RiskRejectedError:
            close_allowed = False
    scenarios.append(_scenario(
        "daily_loss_circuit", "日亏熔断：开仓拦截、减仓放行",
        {"circuit_opened": circuit_open and not liquidated_first,
         "opening_rejected": open_reason is not None,
         "reduce_only_close_allowed": close_allowed},
        {"entry_price": entry, "trigger_price": trigger_price,
         "daily_loss_at_trigger": round(account.daily_loss(), 4),
         "daily_loss_limit": daily_limit,
         "liquidated_first": liquidated_first,
         "opening_rejection": open_reason,
         "equity_after_close": round(account.equity(), 4)}))

    # Next-day reset (computed now, reported after pending) reuses the (now flat) circuit account.
    account.new_day("drill-2")
    reset_ok = not account.circuit_open()
    reopened = False
    if reset_ok and account.equity() > 0:
        mark = account.marks.get(symbol, entry)
        small_qty = min(quantity / 10, account.equity() * lev / mark / 2)
        if small_qty > 0:
            try:
                account.place_order(symbol=symbol, side="buy",
                                    qty=small_qty, leverage=lev)
                reopened = symbol in account.positions
                account.close_position(symbol)
            except RiskRejectedError:
                reopened = False
    next_day_scenario = _scenario(
        "next_day_reset", "次日重置：熔断解除后可重新开仓",
        {"circuit_closed_next_day": reset_ok, "reopen_allowed": reopened},
        {"day_start_equity": round(account.day_start_equity, 4),
         "equity": round(account.equity(), 4)})

    # 2) Kill switch block / close / release.
    account = _drill_account(initial_cash=cash, max_daily_loss=daily_limit,
                             notional=notional, leverage=lev)
    account.on_price(symbol, entry, day="drill-1")
    account.place_order(symbol=symbol, side="buy", qty=quantity,
                        leverage=lev)
    account.engage_kill_switch()
    kill_reason = _rejected(account, symbol=symbol, side="buy",
                            qty=quantity / 10, leverage=lev)
    kill_close = False
    try:
        account.close_position(symbol)
        kill_close = symbol not in account.positions
    except RiskRejectedError:
        kill_close = False
    account.release_kill_switch()
    release_ok = False
    try:
        account.place_order(symbol=symbol, side="buy",
                            qty=quantity / 10, leverage=lev)
        release_ok = symbol in account.positions
        account.close_position(symbol)
    except RiskRejectedError:
        release_ok = False
    scenarios.append(_scenario(
        "kill_switch", "kill switch：拦截开仓、允许平仓、解除恢复",
        {"opening_rejected": kill_reason is not None,
         "close_allowed_while_engaged": kill_close,
         "reopen_after_release": release_ok},
        {"opening_rejection": kill_reason,
         "audit_events": len(account.audit)}))

    # 3) Pending opening order must be dropped at trigger while halted.
    account = _drill_account(initial_cash=cash, max_daily_loss=daily_limit,
                             notional=notional, leverage=lev)
    account.on_price(symbol, entry, day="drill-1")
    pending = account.place_order(
        symbol=symbol, side="buy", qty=quantity / 10, leverage=lev,
        order_type="limit", price=entry * 0.9)
    account.engage_kill_switch()
    account.on_price(symbol, entry * 0.9, day="drill-1")
    pending_dropped = not account.pending \
        and symbol not in account.positions
    dropped_audited = any(
        a.get("event") == "risk_rejected"
        and a.get("order_id") == getattr(pending, "order_id", None)
        for a in account.audit)
    scenarios.append(_scenario(
        "pending_order_blocked", "挂单触发时熔断/kill 拦截：丢弃不开仓",
        {"pending_dropped": pending_dropped,
         "drop_audited": dropped_audited},
        {"trigger_price": round(entry * 0.9, 4),
         "positions_after": len(account.positions),
         "pending_after": len(account.pending)}))

    scenarios.append(next_day_scenario)

    # 5) Liquidation guard at high leverage (daily limit isolated away).
    liq_leverage = 10.0
    liq_qty = min(quantity, cash * liq_leverage / entry / 2)
    account = _drill_account(initial_cash=cash, max_daily_loss=cash,
                             notional=liq_qty * entry,
                             leverage=liq_leverage)
    account.on_price(symbol, entry, day="drill-1")
    account.place_order(symbol=symbol, side="buy", qty=liq_qty,
                        leverage=liq_leverage)
    position = account.positions[symbol]
    liq_price = position.liquidation_price(
        account.limits.maintenance_margin_rate)
    account.on_price(symbol, liq_price * 0.99, day="drill-1")
    liquidated = any(a.get("event") == "liquidation"
                     for a in account.audit)
    scenarios.append(_scenario(
        "liquidation_guard", "强平保护：跌破强平价自动平仓",
        {"liquidation_triggered": liquidated,
         "position_flat_after": symbol not in account.positions},
        {"leverage": liq_leverage, "qty": round(liq_qty, 6),
         "liquidation_price": round(liq_price, 4),
         "shock_price": round(liq_price * 0.99, 4),
         "equity_after": round(account.equity(), 4)}))

    passed = sum(1 for s in scenarios if s["verdict"] == "PASS")
    return {
        "simulated": True,
        "offline": True,
        "disclaimer": DISCLAIMER,
        "note": "风控熔断演练为合成价格路径的纸面账户演练；"
                "不触碰真实账户、真实 key 或文件 kill switch。",
        "parameters": {
            "initial_cash": cash, "max_daily_loss": daily_limit,
            "entry_price": entry, "qty": quantity, "leverage": lev,
            "symbol": symbol,
            # Disclosure: drill accounts deliberately relax the
            # notional/leverage caps to construct scenarios.  This
            # is isolated to the synthetic drill account and never
            # relaxes default/live risk limits.
            "limits_relaxed_for_drill": True,
            "drill_risk_limits": {
                "max_order_notional": max(10_000.0, notional * 2),
                "max_total_notional": max(10_000.0, notional * 2),
                "max_daily_loss": daily_limit,
                "max_leverage": max(20.0, lev),
                "taker_fee_rate": RiskLimits().taker_fee_rate,
                "maker_fee_rate": RiskLimits().maker_fee_rate,
                "slippage_bps": RiskLimits().slippage_bps,
                "maintenance_margin_rate":
                    RiskLimits().maintenance_margin_rate,
            },
            "liquidation_scenario_limits": {
                "max_daily_loss": cash,
                "leverage": 10.0,
                "note": "强平场景隔离日亏熔断（上限=全部权益）"
                        "以单独验证强平保护",
            },
            "isolation": "演练放宽的 caps 仅作用于合成纸面账户，"
                         "与默认/实盘风控上限隔离，"
                         "不代表可放宽真实风控。",
        },
        "verdict": "PASS" if passed == len(scenarios) else "FAIL",
        "passed": passed, "total": len(scenarios),
        "scenarios": scenarios,
    }
