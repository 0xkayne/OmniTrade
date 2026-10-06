"""Pair-band rotation strategy (wraps the existing evaluate_band state machine)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime
from math import isfinite

from src.market.bars import Bar
from src.strategy.base import Signal, Strategy, StrategyPosition
from src.strategy.signals.band import BandRule, BandState, evaluate_band


@dataclass
class PairBandParams:
    buy_drawdown_pct: float = 0.10
    sell_rise_pct: float = 0.15
    window_days: int = 5
    cooldown_hours: float = 6.0

    def __post_init__(self) -> None:
        if not isfinite(self.buy_drawdown_pct) or not 0 <= self.buy_drawdown_pct < 1:
            raise ValueError("buy_drawdown_pct must be finite and in [0, 1)")
        if not isfinite(self.sell_rise_pct) or self.sell_rise_pct < 0:
            raise ValueError("sell_rise_pct must be nonnegative and finite")
        if not isfinite(self.cooldown_hours) or self.cooldown_hours < 0:
            raise ValueError("cooldown_hours must be nonnegative and finite")
        if not isinstance(self.window_days, int) or self.window_days <= 0:
            raise ValueError("window_days must be a positive integer")


class PairBandStrategy(Strategy):
    """Buy when price falls from the recent window high; sell above the buy price.
    Owns the recent-bar window; position and fill facts come from its runner."""

    name = "pair_band"

    def __init__(
        self,
        buy_drawdown_pct: float = 0.10,
        sell_rise_pct: float = 0.15,
        window_days: int = 5,
        cooldown_hours: float = 6.0,
    ) -> None:
        self.params = PairBandParams(buy_drawdown_pct, sell_rise_pct, window_days, cooldown_hours)
        self._rule = BandRule(buy_drawdown_pct, sell_rise_pct, cooldown_hours * 3600)
        self._highs: deque[tuple[float, float]] = deque()
        self._last_bar: Bar | None = None
        self._last_ts: float | None = None

    def reset(self) -> None:
        self._highs.clear()
        self._last_bar = None
        self._last_ts = None

    def on_bar(self, bar: Bar, position: StrategyPosition) -> Signal | None:
        now = datetime.fromisoformat(bar.ts).timestamp()
        if self._last_ts is not None:
            if now < self._last_ts:
                raise ValueError(f"pair_band bars must be time-ordered: {bar.ts}")
            if now > self._last_ts:
                # Delay admission until the next bar so the current high is excluded.
                # A monotonic queue keeps window maintenance linear over the stream.
                while self._highs and self._highs[-1][1] <= self._last_bar.high:
                    self._highs.pop()
                self._highs.append((self._last_ts, self._last_bar.high))
        cutoff = now - self.params.window_days * 86400
        while self._highs and self._highs[0][0] < cutoff:
            self._highs.popleft()
        self._last_bar = bar
        self._last_ts = now
        if not self._highs:
            return None
        window_high = self._highs[0][1]
        sig = evaluate_band(
            self._rule,
            BandState(
                holding=position.quantity > 0,
                buy_price=position.avg_cost if position.quantity > 0 else None,
                last_signal_ts=position.last_fill_ts,
            ),
            bar.close,
            window_high,
            float(bar.context.get("decision_ts", now)),
            buy_allowed=self._allowed_buy(bar),
        )
        if sig is None:
            return None
        return Signal(
            direction=sig.direction,
            price=sig.price,
            trigger=sig.trigger,
            metadata={"buy_price": sig.buy_price, "window_high": sig.window_high},
        )
