"""Execution feedback must affect the next decision in backtests."""

import pytest

from src.market.mtf import iso
from src.strategy.algos.pair_band import PairBandStrategy
from src.strategy.backtest.engine import BacktestEngine
from src.strategy.backtest.portfolio import Portfolio

START = 1_700_000_000_000
STEP = 300_000


def _bundle():
    prices = [(100, 100), (100, 89), (101, 105), (105, 105), (105, 105)]
    return {
        "base": [
            {
                "ts": iso(START + i * STEP),
                "open": opening,
                "high": max(opening, close),
                "low": min(opening, close),
                "close": close,
            }
            for i, (opening, close) in enumerate(prices)
        ],
        "coarse": {},
    }


def _factory():
    return PairBandStrategy(cooldown_hours=0)


def test_stop_target_uses_simulated_fill_instead_of_signal_price():
    portfolio = Portfolio(1000, 100, fee_rate=0)
    engine = BacktestEngine(_factory, slippage_pct=0, mtf_intervals=())
    events = engine.run({"BTC": _bundle()}, portfolio)
    assert [event["direction"] for event in events] == ["buy"]
    assert portfolio.positions["BTC"].avg_cost == 101  # target=116.15; signal89 must not cause a sell at105


def test_equal_time_cash_competition_is_independent_of_input_order():
    engine = BacktestEngine(_factory, slippage_pct=0, mtf_intervals=())
    first = Portfolio(100, 100, fee_rate=0)
    engine.run({"ETH": _bundle(), "BTC": _bundle()}, first)
    second = Portfolio(100, 100, fee_rate=0)
    engine.run({"BTC": _bundle(), "ETH": _bundle()}, second)
    assert first.trades == second.trades
    assert list(first.positions) == ["BTC"]


def test_cash_rejected_buy_never_creates_a_phantom_sell():
    portfolio = Portfolio(50, 100, fee_rate=0)
    events = BacktestEngine(_factory, mtf_intervals=()).run({"BTC": _bundle()}, portfolio)
    assert events == []
    assert portfolio.positions == {}
    assert portfolio.trades == []


@pytest.mark.parametrize(("timeframe", "step"), [("5m", STEP), ("1h", 3_600_000)])
def test_missing_bars_do_not_advance_the_current_decision_clock(timeframe, step):
    observations = [(0, 100, 100), (step, 100, 89), (2 * step, 80, 120), (36_000_000, 120, 120)]
    rows = [
        {
            "ts": iso(START + offset),
            "open": opening,
            "high": max(opening, close),
            "low": min(opening, close),
            "close": close,
        }
        for offset, opening, close in observations
    ]
    engine = BacktestEngine(
        lambda: PairBandStrategy(cooldown_hours=6), slippage_pct=0, mtf_intervals=(), timeframe=timeframe
    )
    events = engine.run({"BTC": {"base": rows}}, Portfolio(1000, 100, fee_rate=0))
    # The first bar after the buy closes before its six-hour cooldown expires;
    # the ten-hour observation cannot make that earlier decision emit a sell.
    assert [event["direction"] for event in events] == ["buy"]


def test_decision_clock_uses_the_configured_non_default_bar_interval():
    rows = [
        {
            "ts": iso(START + index * 3_600_000),
            "open": opening,
            "high": max(opening, close),
            "low": min(opening, close),
            "close": close,
        }
        for index, (opening, close) in enumerate([(100, 100), (100, 89), (80, 120), (120, 120)])
    ]
    engine = BacktestEngine(
        lambda: PairBandStrategy(cooldown_hours=1), slippage_pct=0, mtf_intervals=(), timeframe="1h"
    )
    events = engine.run({"BTC": {"base": rows}}, Portfolio(1000, 100, fee_rate=0))
    assert [event["direction"] for event in events] == ["buy", "sell"]
