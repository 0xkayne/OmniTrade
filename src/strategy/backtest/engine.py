"""Chronological strategy simulation with actual portfolio feedback."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime
from math import isfinite

from src.market.bars import Bar
from src.market.mtf import bar_contexts, interval_ms
from src.strategy.backtest.portfolio import Portfolio
from src.strategy.base import Strategy, StrategyPosition
from src.strategy.mtf import make_buy_prefilter


class BacktestEngine:
    """Fill pending signals at the next open before evaluating that bar's close."""

    def __init__(
        self,
        strategy_factory: Callable[[], Strategy],
        slippage_pct: float = 0.001,
        mtf_intervals: tuple[str, ...] = ("1d",),
        mtf_sma: int = 10,
        timeframe: str = "5m",
    ) -> None:
        if not re.fullmatch(r"[1-9][0-9]*[mhdw]", timeframe):
            raise ValueError("Invalid candle timeframe")
        if not isfinite(slippage_pct) or not 0 <= slippage_pct < 1:
            raise ValueError("Backtest slippage_pct must be finite and in [0, 1)")
        self._factory = strategy_factory
        self._slippage_pct = slippage_pct
        self._mtf_intervals = mtf_intervals
        self._mtf_sma = mtf_sma
        self._bar_seconds = interval_ms(timeframe) / 1000
        self.portfolio: Portfolio | None = None

    def run(self, data: dict[str, dict], portfolio: Portfolio | None = None) -> list[dict]:
        """Return actual simulated fills, using one shared chronological cash pool.

        Equal-time instruments use their full identity as a deterministic tie-break.
        Cash rejection produces no fill and leaves the strategy's position flat.
        """
        self.portfolio = portfolio if portfolio is not None else Portfolio()
        strategies = {}
        contexts = {}
        timeline: dict[float, list[tuple[str, int]]] = {}
        for symbol, bundle in data.items():
            strategy = self._factory()
            strategy.buy_prefilter = make_buy_prefilter(
                self._mtf_intervals[0] if self._mtf_intervals else "", self._mtf_sma
            )
            strategies[symbol] = strategy
            contexts[symbol] = self._build_contexts(bundle["base"], bundle.get("coarse", {}), bundle.get("derived", {}))
            previous = None
            for index, row in enumerate(bundle["base"]):
                stamp = datetime.fromisoformat(row["ts"]).timestamp()
                if previous is not None and stamp <= previous:
                    raise ValueError(f"Backtest bars must be strictly increasing: {symbol}")
                previous = stamp
                timeline.setdefault(stamp, []).append((symbol, index))
        pending = {}
        last_fill = {}
        events = []
        for stamp in sorted(timeline):
            entries = sorted(
                timeline[stamp], key=lambda entry: tuple(data[entry[0]].get("instrument_key", (entry[0],)))
            )
            # All pending fills happen at the open; no close decision can spend future proceeds.
            for symbol, index in entries:
                row = data[symbol]["base"][index]
                signal = pending.pop(symbol, None)
                if signal is None:
                    continue
                event = {
                    "ts": row["ts"],
                    "symbol": symbol,
                    "direction": signal.direction,
                    "price": self._fill_price(row.get("open") or row["close"], signal.direction),
                }
                before = len(self.portfolio.trades)
                self.portfolio.execute(event)
                if len(self.portfolio.trades) != before:
                    last_fill[symbol] = stamp
                    events.append(event)
            for symbol, index in entries:
                row = data[symbol]["base"][index]
                self.portfolio.last_price[symbol] = float(row["close"])
                held = self.portfolio.positions.get(symbol)
                position = StrategyPosition(
                    quantity=held.qty if held else 0.0,
                    avg_cost=held.avg_cost if held else 0.0,
                    last_fill_ts=last_fill.get(symbol),
                )
                context = dict(contexts[symbol][index]) if contexts[symbol] else {}
                # A gap before the next observed bar must not advance this decision's clock.
                context["decision_ts"] = stamp + self._bar_seconds
                signal = strategies[symbol].on_bar(Bar.from_row(row, context), position)
                if signal is not None and index + 1 < len(data[symbol]["base"]):
                    pending[symbol] = signal
            self.portfolio.mark_equity(stamp)
        return events

    def run_symbol(self, symbol: str, bundle: dict) -> list[dict]:
        return self.run({symbol: bundle})

    def _fill_price(self, open_px, direction: str) -> float:
        factor = (1 + self._slippage_pct) if direction == "buy" else (1 - self._slippage_pct)
        return float(open_px) * factor

    def _build_contexts(self, base: list[dict], coarse_map: dict, derived_map: dict) -> list[dict]:
        if not self._mtf_intervals:
            return [{} for _ in base]
        primary = self._mtf_intervals[0]
        return bar_contexts(base, derived_map.get(primary, []), coarse_map.get(primary, []), primary, self._mtf_sma)
