"""Public signal-only adapter for price monitoring, with isolated virtual fills."""

from datetime import datetime

from src.market.bars import Bar
from src.strategy.base import Signal, Strategy, StrategyPosition
from src.strategy.registry import get_strategy


class SignalPreview:
    """Evaluate notifications without acquiring or changing real holdings."""

    def __init__(self, strategy: Strategy) -> None:
        self._strategy = strategy
        self._position = StrategyPosition()

    @property
    def buy_prefilter(self):
        return self._strategy.buy_prefilter

    @buy_prefilter.setter
    def buy_prefilter(self, value) -> None:
        self._strategy.buy_prefilter = value

    def reset(self) -> None:
        self._strategy.reset()
        self._position = StrategyPosition()

    def on_bar(self, bar: Bar) -> Signal | None:
        signal = self._strategy.on_bar(bar, self._position)
        if signal is not None:
            self._position = StrategyPosition(
                quantity=1.0 if signal.direction == "buy" else 0.0,
                avg_cost=signal.price if signal.direction == "buy" else 0.0,
                last_fill_ts=datetime.fromisoformat(bar.ts).timestamp(),
            )
        return signal


def create_signal_preview(name: str = "pair_band", **params) -> SignalPreview:
    """Construct a fresh notification evaluator; no I/O or real execution."""
    return SignalPreview(get_strategy(name, **params))
