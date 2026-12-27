"""Paper trading layer (fully offline simulation, zero real funds).

Local virtual account + simulated matching (market/limit/stop/take-profit),
fee & slippage model, simplified perpetual-swap margin/liquidation model,
risk limits with daily-loss circuit breaker and kill switch, a strategy
interface with a moving-average-cross example, and deterministic backtests
on locally generated sample candles.

Isolation guarantees: this module contains no network code and no path to
a real exchange order. It never imports the OKX connector. State lives in
a local JSON file under ``data/paper_trading/`` when driven through the
tool handler; the engine itself is pure in-memory computation.
"""
from __future__ import annotations

import json
import math
import os
import random
import re
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

_ROOT = Path(__file__).resolve().parents[2]
_STATE_DIR = _ROOT / "data" / "paper_trading"
_ACCOUNT_NAME = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_SYMBOL = re.compile(r"^[A-Z0-9]{2,16}-[A-Z0-9]{2,16}(-SWAP)?$")

# R7 magnitude fences: prices/cash/notionals far beyond any real
# instrument are refused up front so equity arithmetic cannot overflow
# to inf/nan downstream (which would also poison JSON output).
MAX_CANDLE_PRICE = 1e12
MIN_CANDLE_PRICE = 1e-12
MAX_INITIAL_CASH = 1e15
MAX_NOTIONAL_CAP = 1e18
MAX_SAMPLE_CANDLES = 100_000


def is_valid_symbol(symbol: Any) -> bool:
    """Whitelist check shared by strategies/lab/drill (pre-validation,
    so a hostile symbol never reaches rendering or order entry)."""
    return isinstance(symbol, str) and bool(_SYMBOL.match(symbol))


def _finite_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or isinstance(value, (str, bytes)):
        raise ValueError(f"{name} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} must be a finite number") from None
    if not math.isfinite(number):
        raise ValueError(f"{name} must be a finite number")
    return number


def _positive_number(value: Any, name: str,
                     maximum: float | None = None) -> float:
    number = _finite_number(value, name)
    if number <= 0 or (maximum is not None and number > maximum):
        bound = f" and <= {maximum:g}" if maximum is not None else ""
        raise ValueError(f"{name} must be positive{bound}")
    return number


def _check_strategy_common(qty: Any, leverage: Any, symbol: Any) -> None:
    _positive_number(qty, "qty", 1e12)
    _positive_number(leverage, "leverage", 125.0)
    if not is_valid_symbol(symbol):
        raise ValueError(f"invalid symbol: {symbol!r:.64}")


class PaperTradingError(ValueError):
    pass


class RiskRejectedError(PaperTradingError):
    """Order refused by the risk layer; always audited."""


@dataclass(frozen=True)
class RiskLimits:
    max_order_notional: float = 10_000.0
    max_total_notional: float = 30_000.0
    max_daily_loss: float = 500.0
    max_leverage: float = 20.0
    taker_fee_rate: float = 0.0005
    maker_fee_rate: float = 0.0002
    slippage_bps: float = 2.0
    maintenance_margin_rate: float = 0.005

    def __post_init__(self) -> None:
        # Every field finite + in range (R7): a nan/inf/negative fee,
        # slippage or margin rate previously slipped past the old
        # positivity-only check and poisoned fills/liquidation math.
        for name in ("max_order_notional", "max_total_notional",
                     "max_daily_loss"):
            _positive_number(getattr(self, name), name, MAX_NOTIONAL_CAP)
        _positive_number(self.max_leverage, "max_leverage", 125.0)
        for name in ("taker_fee_rate", "maker_fee_rate",
                     "maintenance_margin_rate"):
            value = _finite_number(getattr(self, name), name)
            if not 0 <= value < 1:
                raise ValueError(f"{name} must be in [0, 1)")
        slippage = _finite_number(self.slippage_bps, "slippage_bps")
        if not 0 <= slippage < 10_000:
            raise ValueError("slippage_bps must be in [0, 10000)")


@dataclass
class Position:
    symbol: str
    qty: float            # signed: >0 long, <0 short
    avg_entry: float
    leverage: float

    def notional(self, mark: float) -> float:
        return abs(self.qty) * mark

    def unrealized(self, mark: float) -> float:
        return self.qty * (mark - self.avg_entry)

    def liquidation_price(self, mmr: float) -> float:
        # Simplified isolated-margin estimate.
        if self.qty > 0:
            return max(0.0, self.avg_entry * (1 - 1 / self.leverage + mmr))
        return self.avg_entry * (1 + 1 / self.leverage - mmr)


@dataclass
class PendingOrder:
    order_id: str
    symbol: str
    side: str             # buy | sell
    order_type: str       # limit | stop_loss | take_profit
    qty: float
    trigger_price: float
    leverage: float
    reduce_only: bool = False

    def __post_init__(self) -> None:
        # A persisted/tampered "false" string is truthy in Python and
        # must never become a reduce_only exemption; fail closed.
        if type(self.reduce_only) is not bool:
            raise ValueError("reduce_only must be bool")


@dataclass(frozen=True)
class Fill:
    order_id: str
    symbol: str
    side: str
    qty: float
    price: float
    fee: float
    realized_pnl: float


class PaperAccount:
    """Virtual perpetual-swap account with risk controls and audit trail."""

    def __init__(self, *, initial_cash: float = 10_000.0,
                 limits: RiskLimits | None = None,
                 kill_switch_file: str | Path | None = None):
        cash = _positive_number(initial_cash, "initial_cash",
                                MAX_INITIAL_CASH)
        if limits is not None and not isinstance(limits, RiskLimits):
            raise ValueError("limits must be RiskLimits")
        self.cash = cash
        self.initial_cash = cash
        self.limits = limits or RiskLimits()
        self.positions: dict[str, Position] = {}
        self.pending: list[PendingOrder] = []
        self.marks: dict[str, float] = {}
        self.realized_pnl = 0.0
        self.fees_paid = 0.0
        self.day_start_equity = float(initial_cash)
        self.current_day: str | None = None
        self.kill_engaged = False
        self.kill_switch_file = (Path(kill_switch_file)
                                 if kill_switch_file else None)
        self.audit: list[dict[str, Any]] = []
        self.closed_trades: list[float] = []  # realized pnl per close

    # -- accounting ------------------------------------------------------
    def equity(self) -> float:
        return self.cash + sum(p.unrealized(self.marks.get(s, p.avg_entry))
                               for s, p in self.positions.items())

    def used_margin(self) -> float:
        return sum(p.notional(self.marks.get(s, p.avg_entry)) / p.leverage
                   for s, p in self.positions.items())

    def total_notional(self) -> float:
        return sum(p.notional(self.marks.get(s, p.avg_entry))
                   for s, p in self.positions.items())

    def _audit(self, event: str, **fields: Any) -> None:
        self.audit.append({"event": event, **fields})

    def _reject(self, reason: str, **fields: Any) -> RiskRejectedError:
        self._audit("risk_rejected", reason=reason, **fields)
        return RiskRejectedError(reason)

    # -- kill switch / circuit breaker -----------------------------------
    def engage_kill_switch(self) -> None:
        self.kill_engaged = True
        self._audit("kill_switch_engaged")

    def release_kill_switch(self) -> None:
        self.kill_engaged = False
        self._audit("kill_switch_released")

    def kill_active(self) -> bool:
        if self.kill_engaged:
            return True
        return bool(self.kill_switch_file
                    and self.kill_switch_file.exists())

    def daily_loss(self) -> float:
        return self.day_start_equity - self.equity()

    def circuit_open(self) -> bool:
        return self.daily_loss() >= self.limits.max_daily_loss

    def new_day(self, day: str) -> None:
        self.current_day = day
        self.day_start_equity = self.equity()
        self._audit("new_day", day=day, equity=self.day_start_equity)

    # -- order entry -----------------------------------------------------
    def place_order(self, *, symbol: str, side: str, qty: float,
                    order_type: str = "market", price: float | None = None,
                    leverage: float = 1.0,
                    reduce_only: bool = False) -> Fill | PendingOrder:
        if not is_valid_symbol(symbol):
            raise self._reject("invalid symbol",
                               symbol=repr(symbol)[:64])
        if side not in ("buy", "sell"):
            raise self._reject("side must be buy or sell", side=side)
        if order_type not in ("market", "limit", "stop_loss",
                              "take_profit"):
            raise self._reject("unknown order_type", order_type=order_type)
        if type(reduce_only) is not bool:
            raise self._reject("reduce_only must be bool",
                               reduce_only=repr(reduce_only))
        try:
            qty = _positive_number(qty, "qty", 1e12)
            leverage = _finite_number(leverage, "leverage")
        except ValueError as exc:
            raise self._reject(str(exc)) from None
        if not 1 <= leverage <= self.limits.max_leverage:
            raise self._reject(
                f"leverage {leverage} exceeds cap "
                f"{self.limits.max_leverage}", leverage=leverage)
        mark = self.marks.get(symbol)
        if mark is None:
            raise self._reject("no mark price; call on_price first",
                               symbol=symbol)
        ref_price = price if price is not None else mark
        try:
            ref_price = _positive_number(ref_price, "price",
                                         MAX_CANDLE_PRICE)
        except ValueError:
            raise self._reject("price must be positive/finite",
                               price=repr(price)[:64]) from None
        if order_type != "market" and price is None:
            raise self._reject(f"{order_type} order requires price")
        notional = qty * ref_price
        if notional > self.limits.max_order_notional:
            raise self._reject(
                f"order notional {notional:.2f} exceeds single-order cap "
                f"{self.limits.max_order_notional}", notional=notional)
        # reduce_only is judged against the actual position, never
        # trusted as a label: with no position, on the same side, or
        # for more than the position holds, a reduce_only order would
        # open/flip exposure and is refused outright. This also seals
        # the kill-switch / circuit-breaker bypass the flag used to
        # grant to opening orders.
        reducing = self._is_reducing(symbol, side, qty)
        if reduce_only and not reducing:
            raise self._reject(
                "reduce_only order does not reduce the current "
                "position (no position, wrong side, or qty exceeds "
                "position); opening/flipping via reduce_only refused",
                symbol=symbol, side=side, qty=qty)
        # Opening is a property of the position effect, not the flag.
        opening = not reducing
        if opening:
            if self.kill_active():
                raise self._reject("kill switch engaged; new orders halted")
            if self.circuit_open():
                raise self._reject(
                    f"daily loss circuit breaker open "
                    f"(loss {self.daily_loss():.2f} >= "
                    f"{self.limits.max_daily_loss})")
            if self.total_notional() + notional \
                    > self.limits.max_total_notional:
                raise self._reject(
                    "total notional cap exceeded",
                    total=self.total_notional(), notional=notional)
            margin_needed = notional / leverage
            if margin_needed > self.equity() - self.used_margin():
                raise self._reject(
                    "insufficient free margin",
                    margin_needed=margin_needed,
                    free=self.equity() - self.used_margin())
        order_id = uuid.uuid4().hex[:16]
        if order_type == "market" or (
                order_type == "limit" and (
                    (side == "buy" and mark <= price)
                    or (side == "sell" and mark >= price))):
            return self._fill(order_id, symbol, side, qty, leverage,
                              maker=order_type == "limit")
        pending = PendingOrder(order_id, symbol, side, order_type, qty,
                               float(price), leverage, reduce_only)
        self.pending.append(pending)
        self._audit("order_pending", order_id=order_id, symbol=symbol,
                    side=side, order_type=order_type, qty=qty,
                    trigger_price=price)
        return pending

    def _is_reducing(self, symbol: str, side: str, qty: float) -> bool:
        pos = self.positions.get(symbol)
        if pos is None or pos.qty == 0:
            return False
        return (pos.qty > 0) != (side == "buy") \
            and qty <= abs(pos.qty) + 1e-12

    def _fill(self, order_id: str, symbol: str, side: str, qty: float,
              leverage: float, *, maker: bool = False,
              at_price: float | None = None) -> Fill:
        mark = at_price if at_price is not None else self.marks[symbol]
        slip = self.limits.slippage_bps / 10_000
        if maker:
            exec_price = mark
        elif side == "buy":
            exec_price = mark * (1 + slip)
        else:
            exec_price = mark * (1 - slip)
        fee = qty * exec_price * (self.limits.maker_fee_rate if maker
                                  else self.limits.taker_fee_rate)
        if not (math.isfinite(exec_price) and exec_price > 0
                and math.isfinite(fee)):
            raise PaperTradingError(
                "fill price/fee overflow; order refused")
        signed = qty if side == "buy" else -qty
        realized = 0.0
        pos = self.positions.get(symbol)
        if pos is None or pos.qty == 0 or (pos.qty > 0) == (signed > 0):
            if pos is None:
                pos = Position(symbol, 0.0, exec_price, leverage)
                self.positions[symbol] = pos
            total = abs(pos.qty) + qty
            pos.avg_entry = (pos.avg_entry * abs(pos.qty)
                             + exec_price * qty) / total
            pos.qty += signed
            pos.leverage = leverage
        else:
            closing = min(qty, abs(pos.qty))
            realized = closing * (exec_price - pos.avg_entry) \
                * (1 if pos.qty > 0 else -1)
            self.cash += realized
            self.realized_pnl += realized
            self.closed_trades.append(realized)
            pos.qty += signed
            if pos.qty == 0:
                del self.positions[symbol]
            elif (pos.qty > 0) == (signed > 0) and qty > closing:
                pos.avg_entry = exec_price  # flipped remainder
                pos.leverage = leverage
        self.cash -= fee
        self.fees_paid += fee
        fill = Fill(order_id, symbol, side, qty, exec_price, fee, realized)
        self._audit("fill", order_id=order_id, symbol=symbol, side=side,
                    qty=qty, price=exec_price, fee=fee,
                    realized_pnl=realized)
        return fill

    def close_position(self, symbol: str) -> Fill:
        pos = self.positions.get(symbol)
        if pos is None or pos.qty == 0:
            raise self._reject("no open position", symbol=symbol)
        side = "sell" if pos.qty > 0 else "buy"
        return self._fill(uuid.uuid4().hex[:16], symbol, side,
                          abs(pos.qty), pos.leverage)

    def cancel_pending(self, order_id: str) -> bool:
        before = len(self.pending)
        self.pending = [o for o in self.pending if o.order_id != order_id]
        cancelled = len(self.pending) != before
        if cancelled:
            self._audit("order_cancelled", order_id=order_id)
        return cancelled

    # -- market data / triggers ------------------------------------------
    def on_price(self, symbol: str, price: float, *,
                 day: str | None = None) -> list[Fill]:
        if not is_valid_symbol(symbol):
            raise PaperTradingError(
                f"invalid symbol: {symbol!r:.64}")
        try:
            price = _positive_number(price, "price", MAX_CANDLE_PRICE)
        except ValueError:
            raise PaperTradingError(
                "price must be positive/finite") from None
        if day is not None and day != self.current_day:
            self.new_day(day)
        self.marks[symbol] = float(price)
        fills: list[Fill] = []
        still_pending: list[PendingOrder] = []
        for order in self.pending:
            if order.symbol != symbol or not self._triggered(order, price):
                still_pending.append(order)
                continue
            # Re-judge at trigger time against the position as it is
            # NOW: a reduce_only order whose position has since closed
            # or shrunk (e.g. an earlier pending order filled first)
            # must not open/flip, and an opening/flipping pending
            # order faces kill switch / circuit breaker / caps again
            # regardless of how it was labelled at placement.
            reducing = self._is_reducing(symbol, order.side, order.qty)
            if order.reduce_only and not reducing:
                self._audit(
                    "risk_rejected",
                    reason="pending reduce_only order no longer "
                           "reduces the current position; dropped "
                           "instead of opening/flipping",
                    order_id=order.order_id)
                continue  # dropped, not kept
            if not reducing:
                trigger_notional = order.qty * price
                blocked_reason = None
                if self.kill_active() or self.circuit_open():
                    blocked_reason = ("pending opening order blocked by "
                                      "kill switch / circuit breaker")
                elif self.total_notional() + trigger_notional \
                        > self.limits.max_total_notional:
                    blocked_reason = ("pending opening order exceeds "
                                      "total notional cap at trigger")
                elif trigger_notional / order.leverage \
                        > self.equity() - self.used_margin():
                    blocked_reason = ("pending opening order exceeds "
                                      "free margin at trigger")
                if blocked_reason is not None:
                    self._audit("risk_rejected", reason=blocked_reason,
                                order_id=order.order_id)
                    continue  # dropped, not kept
            fills.append(self._fill(
                order.order_id, symbol, order.side, order.qty,
                order.leverage, maker=order.order_type == "limit",
                at_price=order.trigger_price
                if order.order_type == "limit" else price))
        self.pending = still_pending
        # Liquidation check (simplified isolated model).
        pos = self.positions.get(symbol)
        if pos is not None:
            liq = pos.liquidation_price(
                self.limits.maintenance_margin_rate)
            breached = price <= liq if pos.qty > 0 else price >= liq
            if breached:
                self._audit("liquidation", symbol=symbol, price=price,
                            liquidation_price=liq, qty=pos.qty)
                fills.append(self.close_position(symbol))
        return fills

    @staticmethod
    def _triggered(order: PendingOrder, price: float) -> bool:
        if order.order_type == "limit":
            return price <= order.trigger_price if order.side == "buy" \
                else price >= order.trigger_price
        if order.order_type == "stop_loss":
            # Protective: sell-stop triggers falling, buy-stop rising.
            return price <= order.trigger_price if order.side == "sell" \
                else price >= order.trigger_price
        # take_profit: sell triggers rising, buy triggers falling.
        return price >= order.trigger_price if order.side == "sell" \
            else price <= order.trigger_price

    # -- reporting / persistence -----------------------------------------
    def status(self) -> dict[str, Any]:
        return {
            "simulated": True,
            "equity": round(self.equity(), 4),
            "cash": round(self.cash, 4),
            "initial_cash": self.initial_cash,
            "realized_pnl": round(self.realized_pnl, 4),
            "fees_paid": round(self.fees_paid, 4),
            "used_margin": round(self.used_margin(), 4),
            "total_notional": round(self.total_notional(), 4),
            "daily_loss": round(self.daily_loss(), 4),
            "circuit_open": self.circuit_open(),
            "kill_active": self.kill_active(),
            "positions": [{
                "symbol": p.symbol, "qty": p.qty,
                "avg_entry": round(p.avg_entry, 4),
                "leverage": p.leverage,
                "mark": self.marks.get(p.symbol),
                "unrealized_pnl": round(p.unrealized(
                    self.marks.get(p.symbol, p.avg_entry)), 4),
                "liquidation_price": round(p.liquidation_price(
                    self.limits.maintenance_margin_rate), 4),
            } for p in self.positions.values()],
            "pending_orders": len(self.pending),
            "audit_events": len(self.audit),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "cash": self.cash, "initial_cash": self.initial_cash,
            "realized_pnl": self.realized_pnl,
            "fees_paid": self.fees_paid,
            "day_start_equity": self.day_start_equity,
            "current_day": self.current_day,
            "kill_engaged": self.kill_engaged,
            "marks": self.marks,
            "positions": [vars(p) for p in self.positions.values()],
            "pending": [vars(o) for o in self.pending],
            "closed_trades": self.closed_trades,
            "audit": self.audit[-500:],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any],
                  limits: RiskLimits | None = None) -> "PaperAccount":
        account = cls(initial_cash=data["initial_cash"], limits=limits)
        account.cash = data["cash"]
        account.realized_pnl = data["realized_pnl"]
        account.fees_paid = data["fees_paid"]
        account.day_start_equity = data["day_start_equity"]
        account.current_day = data.get("current_day")
        account.kill_engaged = bool(data.get("kill_engaged"))
        account.marks = dict(data.get("marks") or {})
        account.positions = {p["symbol"]: Position(**p)
                             for p in data.get("positions") or []}
        account.pending = [PendingOrder(**o)
                           for o in data.get("pending") or []]
        account.closed_trades = list(data.get("closed_trades") or [])
        account.audit = list(data.get("audit") or [])
        return account


# ---------------------------------------------------------------- strategy
@dataclass(frozen=True)
class Candle:
    ts: int
    open: float
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class Signal:
    side: str          # buy | sell | close
    qty: float
    leverage: float = 1.0


class Strategy(Protocol):
    def on_candle(self, candle: Candle,
                  account: PaperAccount) -> Signal | None: ...


class MovingAverageCross:
    """Long when fast MA crosses above slow MA; close on cross down.

    ``direction="both"`` also shorts on cross down and flips the whole
    position in one order on each reversal.
    """

    def __init__(self, *, fast: int = 5, slow: int = 20, qty: float = 0.1,
                 leverage: float = 1.0, symbol: str = "BTC-USDT-SWAP",
                 direction: str = "long"):
        if isinstance(fast, bool) or not isinstance(fast, int) \
                or isinstance(slow, bool) or not isinstance(slow, int):
            raise ValueError("fast/slow must be integers")
        if not 1 <= fast < slow:
            raise ValueError("require 1 <= fast < slow")
        if direction not in ("long", "both"):
            raise ValueError("direction must be 'long' or 'both'")
        _check_strategy_common(qty, leverage, symbol)
        self.fast, self.slow = fast, slow
        self.qty, self.leverage, self.symbol = qty, leverage, symbol
        self.direction = direction
        # Sliding windows with running sums: O(1) per candle instead
        # of re-summing window slices (quadratic on large windows).
        self._fast_window: deque[float] = deque(maxlen=fast)
        self._slow_window: deque[float] = deque(maxlen=slow)
        self._fast_sum = 0.0
        self._slow_sum = 0.0
        self._seen = 0
        self._prev_diff: float | None = None

    def on_candle(self, candle: Candle,
                  account: PaperAccount) -> Signal | None:
        close = float(candle.close)
        if len(self._fast_window) == self.fast:
            self._fast_sum -= self._fast_window[0]
        if len(self._slow_window) == self.slow:
            self._slow_sum -= self._slow_window[0]
        self._fast_window.append(close)
        self._slow_window.append(close)
        self._fast_sum += close
        self._slow_sum += close
        self._seen += 1
        if self._seen < self.slow:
            return None
        fast_ma = self._fast_sum / self.fast
        slow_ma = self._slow_sum / self.slow
        diff = fast_ma - slow_ma
        prev, self._prev_diff = self._prev_diff, diff
        if prev is None:
            return None
        pos = account.positions.get(self.symbol)
        held = pos.qty if pos is not None else 0.0
        if prev <= 0 < diff and held <= 0:
            # Flip: cover any short plus open the long in one order.
            return Signal("buy", self.qty + abs(held), self.leverage)
        if prev >= 0 > diff:
            if self.direction == "both" and held >= 0:
                return Signal("sell", self.qty + abs(held),
                              self.leverage)
            if held > 0:
                return Signal("close", abs(held), pos.leverage)
        return None


def check_candle(candle: Any) -> Candle:
    """Type/magnitude fence for one candle (shared by lab/backtest).

    Rejects non-Candle rows, bool/str/non-finite prices and prices
    outside [MIN_CANDLE_PRICE, MAX_CANDLE_PRICE] whose ratios could
    overflow equity arithmetic.  OHLC consistency / ordering stay
    with the stricter lab validator.
    """
    if not isinstance(candle, Candle):
        raise PaperTradingError("candles must be Candle rows")
    if isinstance(candle.ts, bool) or not isinstance(candle.ts, int) \
            or abs(candle.ts) > 10**15:
        raise PaperTradingError("candle timestamp must be a bounded int")
    for value in (candle.open, candle.high, candle.low, candle.close):
        number = _finite_number(value, "candle price")
        if not MIN_CANDLE_PRICE <= number <= MAX_CANDLE_PRICE:
            raise PaperTradingError(
                "candle price magnitude out of supported range")
    return candle


def generate_sample_candles(*, count: int = 500, seed: int = 42,
                            start_price: float = 50_000.0) -> list[Candle]:
    """Deterministic synthetic candles (sine trend + seeded noise)."""
    if isinstance(count, bool) or not isinstance(count, int) \
            or not 1 <= count <= MAX_SAMPLE_CANDLES:
        raise PaperTradingError(
            f"count must be an integer in 1..{MAX_SAMPLE_CANDLES}")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise PaperTradingError("seed must be an integer")
    price = _positive_number(start_price, "start_price",
                             MAX_CANDLE_PRICE)
    rng = random.Random(seed)
    candles: list[Candle] = []
    for i in range(count):
        drift = math.sin(i / 40.0) * 0.0015
        shock = rng.gauss(0, 0.004)
        open_price = price
        close = price * (1 + drift + shock)
        high = max(open_price, close) * (1 + abs(rng.gauss(0, 0.001)))
        low = min(open_price, close) * (1 - abs(rng.gauss(0, 0.001)))
        candles.append(Candle(i, open_price, high, low, close))
        price = close
    return candles


def run_backtest(strategy: Strategy, candles: list[Candle], *,
                 symbol: str = "BTC-USDT-SWAP",
                 initial_cash: float = 10_000.0,
                 limits: RiskLimits | None = None) -> dict[str, Any]:
    if not is_valid_symbol(symbol):
        raise PaperTradingError(f"invalid symbol: {symbol!r:.64}")
    if isinstance(candles, (str, bytes)) or candles is None:
        raise PaperTradingError("candles must be a sequence of Candle")
    try:
        rows = [check_candle(candle) for candle in candles]
    except TypeError:
        raise PaperTradingError(
            "candles must be a sequence of Candle") from None
    account = PaperAccount(initial_cash=initial_cash, limits=limits)
    equity_curve: list[float] = []
    rejected = 0
    for candle in rows:
        # Daily-loss breaker resets per calendar day: real candles carry
        # ms timestamps; synthetic ones are hourly indices.
        day = str(candle.ts // 86_400_000 if candle.ts > 10**11
                  else candle.ts // 24)
        account.on_price(symbol, candle.close, day=day)
        signal = strategy.on_candle(candle, account)
        if signal is not None:
            try:
                if signal.side == "close":
                    if symbol in account.positions:
                        account.close_position(symbol)
                else:
                    pos = account.positions.get(symbol)
                    held = pos.qty if pos is not None else 0.0
                    if held and (held > 0) != (signal.side == "buy") \
                            and signal.qty > abs(held):
                        # Flip = close + open as separate orders, so
                        # each leg faces the single-order cap and risk
                        # checks on its own.
                        account.close_position(symbol)
                        account.place_order(
                            symbol=symbol, side=signal.side,
                            qty=signal.qty - abs(held),
                            leverage=signal.leverage)
                    else:
                        account.place_order(
                            symbol=symbol, side=signal.side,
                            qty=signal.qty, leverage=signal.leverage)
            except RiskRejectedError:
                rejected += 1
        equity = account.equity()
        if not math.isfinite(equity):
            raise PaperTradingError("equity overflow during backtest")
        equity_curve.append(equity)
    if symbol in account.positions and rows:
        account.on_price(symbol, rows[-1].close)
        account.close_position(symbol)
        equity_curve.append(account.equity())
    peak, max_drawdown = -math.inf, 0.0
    for value in equity_curve:
        peak = max(peak, value)
        if peak > 0:
            max_drawdown = max(max_drawdown, (peak - value) / peak)
    wins = sum(1 for pnl in account.closed_trades if pnl > 0)
    trades = len(account.closed_trades)
    return {
        "simulated": True,
        "candles": len(rows),
        "initial_cash": initial_cash,
        "final_equity": round(account.equity(), 4),
        "total_return_pct": round(
            (account.equity() / initial_cash - 1) * 100, 4),
        "max_drawdown_pct": round(max_drawdown * 100, 4),
        "trades": trades,
        "wins": wins,
        "win_rate_pct": round(wins / trades * 100, 2) if trades else 0.0,
        "fees_paid": round(account.fees_paid, 4),
        "risk_rejections": rejected,
    }


# ------------------------------------------------------------- tool handler
def _state_path(account_name: str) -> Path:
    if not _ACCOUNT_NAME.match(account_name or ""):
        raise PaperTradingError("invalid paper account name")
    return _STATE_DIR / f"{account_name}.json"


def _load(account_name: str) -> PaperAccount:
    path = _state_path(account_name)
    if path.exists():
        return PaperAccount.from_dict(
            json.loads(path.read_text(encoding="utf-8")))
    return PaperAccount()


def _save(account_name: str, account: PaperAccount) -> None:
    path = _state_path(account_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(account.to_dict(), ensure_ascii=False,
                               allow_nan=False),
                   encoding="utf-8")
    os.replace(tmp, path)


def _num(arguments: dict[str, Any], key: str,
         default: float | None = None) -> float:
    raw = arguments.get(key)
    if raw is None or raw == "":
        if default is None:
            raise PaperTradingError(f"{key} is required")
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise PaperTradingError(f"{key} must be numeric") from None
    if not math.isfinite(value):
        raise PaperTradingError(f"{key} must be finite")
    return value


def paper_trade(arguments: dict[str, Any]) -> str:
    """Tool handler (capability ``paper.trade``, risk ``simulated``).

    Reachable only when the gateway and loop explicitly enable paper
    trading. Simulated fills only; there is no real-order path here.
    """
    action = arguments.get("action")
    account_name = arguments.get("account") or "default"
    if action == "backtest":
        report = run_backtest(
            MovingAverageCross(
                fast=int(_num(arguments, "fast", 5)),
                slow=int(_num(arguments, "slow", 20)),
                qty=_num(arguments, "qty", 0.1)),
            generate_sample_candles(
                count=int(_num(arguments, "candles", 500)),
                seed=int(_num(arguments, "seed", 42))))
        return json.dumps(report, ensure_ascii=False, allow_nan=False)
    account = _load(account_name)
    if action == "status":
        return json.dumps(account.status(), ensure_ascii=False,
                           allow_nan=False)
    symbol = arguments.get("symbol") or "BTC-USDT-SWAP"
    try:
        if action == "mark":
            fills = account.on_price(symbol, _num(arguments, "price"))
            result: dict[str, Any] = {
                "fills": [vars(f) for f in fills],
                "status": account.status()}
        elif action == "place_order":
            if arguments.get("price"):
                account.on_price(symbol, _num(arguments, "price"))
            outcome = account.place_order(
                symbol=symbol,
                side=arguments.get("side") or "",
                qty=_num(arguments, "qty"),
                order_type=arguments.get("order_type") or "market",
                price=_num(arguments, "limit_price", 0.0) or None,
                leverage=_num(arguments, "leverage", 1.0),
                reduce_only=arguments.get("reduce_only") is True)
            result = {"outcome": vars(outcome), "status": account.status()}
        elif action == "close":
            if arguments.get("price"):
                account.on_price(symbol, _num(arguments, "price"))
            result = {"fill": vars(account.close_position(symbol)),
                      "status": account.status()}
        elif action == "kill":
            account.engage_kill_switch()
            result = {"status": account.status()}
        elif action == "release_kill":
            account.release_kill_switch()
            result = {"status": account.status()}
        else:
            raise PaperTradingError(f"unknown action: {action!r}")
    except RiskRejectedError as exc:
        _save(account_name, account)  # rejection audit must persist
        return json.dumps({"status": "risk_rejected", "reason": str(exc),
                           "account": account.status()},
                          ensure_ascii=False, allow_nan=False)
    _save(account_name, account)
    return json.dumps(result, ensure_ascii=False, allow_nan=False)
