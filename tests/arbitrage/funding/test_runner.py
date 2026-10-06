"""Funding business state follows actual L2 results and owned positions."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.arbitrage.funding.comparator import FundingSpread
from src.arbitrage.funding.position_manager import HedgedPosition, HedgedPositionManager
from src.arbitrage.funding.runner import ArbConfig, AutoArbRunner, _find_spread
from src.market.pair_matcher import CrossVenuePair
from src.persistence.store import PersistenceStore
from tests.coordinator.conftest import make_btc_usdt_perp


def make_mock_pair(base="BTC", venue_a="binance", venue_b="hyperliquid"):
    return CrossVenuePair(base, venue_a, venue_b, make_btc_usdt_perp(venue_a), make_btc_usdt_perp(venue_b))


def _spread(signal="open_long_a_short_b"):
    return FundingSpread(make_mock_pair(), -0.0001, 0.005, 0.0051, 100, None, None, signal)


def _runner(status="ALL_FILLED", signal="open_long_a_short_b", dry_run=False):
    spread = _spread(signal)
    pm = SimpleNamespace(
        record_open=AsyncMock(),
        record_close=AsyncMock(),
        get_open_positions=AsyncMock(return_value=[]),
        restore_open_position=AsyncMock(return_value=False),
    )
    submitted = []

    async def submit(intent):
        submitted.append(intent)
        return {
            "status": status,
            "intent_id": intent.intent_id,
            "legs": [{"leg_id": "long", "venue": leg.instrument.venue} for leg in intent.legs],
        }

    quotes = SimpleNamespace(
        fetch=AsyncMock(side_effect=lambda inst: SimpleNamespace(mid_price=100 if inst.venue == "binance" else 110))
    )
    inventory = AsyncMock(
        side_effect=lambda owner, task, inst: {"qty_native": "0.9" if inst.venue == "binance" else "-0.9"}
    )
    runner = AutoArbRunner(
        SimpleNamespace(scan_once=AsyncMock(return_value=[spread])),
        pm,
        submit,
        ArbConfig(notional_per_leg=100, dry_run=dry_run, min_spread_pct=0),
        quote_fetcher=quotes,
        get_position=inventory,
    )
    return runner, pm, submitted, spread


@pytest.mark.asyncio
async def test_open_submits_equal_exposure_despite_different_venue_prices():
    runner, pm, submitted, spread = _runner()
    await runner._open_position(spread)
    assert len(submitted) == 1
    assert [leg.quantity_native for leg in submitted[0].legs] == [0.904, 0.904]
    assert submitted[0].owner == "arbitrage.funding"
    assert pm.record_open.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["REJECTED", "DRY_RUN", "ROLLED_BACK", "NEEDS_MANUAL"])
async def test_unexecuted_or_compensated_result_never_creates_open_position(status):
    runner, pm, submitted, spread = _runner(status)
    await runner._open_position(spread)
    assert len(submitted) == 1
    pm.record_open.assert_not_awaited()


@pytest.mark.asyncio
async def test_reverse_signal_records_actual_long_and_short_venues():
    runner, pm, submitted, spread = _runner(signal="open_short_a_long_b")
    await runner._open_position(spread)
    pair = pm.record_open.call_args.kwargs["pair"]
    assert (pair.venue_a, pair.venue_b) == ("hyperliquid", "binance")
    assert [(leg.instrument.venue, leg.side) for leg in submitted[0].legs] == [
        ("hyperliquid", "buy"),
        ("binance", "sell"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,closed", [("ALL_FILLED", True), ("ROLLED_BACK", False), ("NEEDS_MANUAL", False), ("REJECTED", False)]
)
async def test_close_uses_owned_quantities_and_only_marks_actual_completion(status, closed):
    runner, pm, submitted, spread = _runner(status)
    position = HedgedPosition("hp-1", spread.pair, "open-1", "long", "short", 10000, 0, None, None)
    await runner._close_position(position)
    assert len(submitted) == 1
    assert [leg.quantity_native for leg in submitted[0].legs] == [0.9, 0.9]
    assert all(leg.position_effect == "close" for leg in submitted[0].legs)
    assert [leg.side for leg in submitted[0].legs] == ["sell", "buy"]
    assert pm.record_close.await_count == int(closed)


@pytest.mark.asyncio
async def test_dry_run_never_submits():
    runner, pm, submitted, _spread_value = _runner(dry_run=True)
    await runner._tick()
    assert submitted == []
    pm.record_open.assert_not_awaited()


def test_find_spread_requires_the_same_pair_not_only_base():
    spread = _spread()
    other = replace(spread, pair=make_mock_pair(venue_b="arcus"))
    assert _find_spread(SimpleNamespace(pair=spread.pair), [other, spread]) is spread
    assert _find_spread(SimpleNamespace(pair=spread.pair), [other]) is None


def test_find_spread_does_not_mix_contracts_or_networks():
    spread = _spread()
    other_pair = replace(spread.pair, instrument_a=replace(spread.pair.instrument_a, venue_symbol="BTC/USDC:USDC"))
    assert _find_spread(SimpleNamespace(pair=spread.pair), [replace(spread, pair=other_pair)]) is None


@pytest.mark.parametrize("reverse_pair", [False, True])
def test_profitable_signal_reversal_exits_the_original_hedge(reverse_pair):
    runner, _, _, spread = _runner(signal="open_short_a_long_b")
    spread = replace(spread, is_profitable=True, spread=-abs(spread.spread))
    position = HedgedPosition("hp-1", spread.pair, "open-1", "long", "short", 100, 0, None, None)
    if reverse_pair:
        spread = replace(
            spread,
            pair=replace(
                spread.pair,
                venue_a=spread.pair.venue_b,
                venue_b=spread.pair.venue_a,
                instrument_a=spread.pair.instrument_b,
                instrument_b=spread.pair.instrument_a,
            ),
            signal="open_long_a_short_b",
            spread=abs(spread.spread),
        )
    assert spread.is_profitable
    assert runner._should_close(position, spread)


def test_entry_threshold_does_not_reverse_the_direction_of_an_existing_profitable_hedge():
    runner, _, _, spread = _runner()
    pair = replace(
        spread.pair,
        venue_a=spread.pair.venue_b,
        venue_b=spread.pair.venue_a,
        instrument_a=spread.pair.instrument_b,
        instrument_b=spread.pair.instrument_a,
    )
    position = HedgedPosition("hp-1", pair, "open-1", "long", "short", 100, 0, None, None)
    spread = replace(spread, signal="none", spread=-0.00005, is_profitable=True)
    assert not runner._should_close(position, spread)


@pytest.mark.asyncio
async def test_base_filter_never_closes_an_unselected_existing_position():
    runner, pm, _, spread = _runner()
    runner._base_filter = ["BTC"]
    pm.get_open_positions.return_value = [
        HedgedPosition("eth-position", replace(spread.pair, base="ETH"), "open-eth", "a", "b", 100, 0, None, None)
    ]
    runner._close_position = AsyncMock()
    runner._open_position = AsyncMock()
    await runner._tick()
    runner._close_position.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("quantities", [(0, -1), (1, 1), (1, -0.5)])
async def test_restart_does_not_restore_an_incomplete_or_unmatched_hedge(quantities):
    store = SimpleNamespace(list_owned_intents=AsyncMock())
    manager = HedgedPositionManager(store)
    inventory = AsyncMock(side_effect=[{"qty_native": str(value)} for value in quantities])
    with pytest.raises(ValueError, match="explicit recovery required"):
        await manager.restore_open_position(make_mock_pair(), "task", inventory)
    store.list_owned_intents.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_legacy_execution_context_requires_explicit_recovery(tmp_path):
    store = PersistenceStore(tmp_path / "positions.db", tmp_path / "audit")
    await store.initialize()
    try:
        await store.create_hedged_position(
            position_id="legacy",
            base="BTC",
            venue_long="binance",
            venue_short="hyperliquid",
            notional_usd=100,
            intent_open="missing",
            leg_long_id="a",
            leg_short_id="b",
        )
        with pytest.raises(ValueError, match="execution context is missing"):
            await HedgedPositionManager(store).get_open_positions()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_funding_roundtrip_and_restart_repair_use_shared_execution_facts(tmp_path):
    from src.market.quote_fetcher import QuoteFetcher
    from tests.arbitrage.spread.test_canary import CanaryExchange, CanaryRunner

    store = PersistenceStore(tmp_path / "funding.db", tmp_path / "audit")
    await store.initialize()
    exchanges = {
        "arcus": CanaryExchange("arcus", "BTC-USD", "USD"),
        "hyperliquid": CanaryExchange("hyperliquid", "BTC/USDC:USDC", "USDC"),
    }
    kernel = CanaryRunner(exchanges, store).orchestrator
    pair = CrossVenuePair(
        "BTC", "arcus", "hyperliquid", exchanges["arcus"].instrument, exchanges["hyperliquid"].instrument
    )
    spread = replace(_spread(), pair=pair)
    manager = HedgedPositionManager(store)
    runner = AutoArbRunner(
        None,
        manager,
        kernel.submit,
        ArbConfig(notional_per_leg=100),
        quote_fetcher=QuoteFetcher(exchanges),
        get_position=kernel.get_position,
    )
    try:
        # A crash after the kernel commits success but before the business row is written.
        record_open = manager.record_open
        manager.record_open = AsyncMock(side_effect=OSError("synthetic business-record failure"))
        await runner._open_position(spread)
        assert len(exchanges["arcus"].requests) == 1
        assert await store.get_open_hedged_positions() == []
        manager.record_open = record_open
        await runner._open_position(spread)
        assert len(exchanges["arcus"].requests) == 1  # Recovery never repeats the opening.
        positions = await manager.get_open_positions()
        assert len(positions) == 1
        assert positions[0].pair.instrument_a == pair.instrument_a

        # A second crash after a completed L2 close is repaired on the next read.
        record_close = manager.record_close
        manager.record_close = AsyncMock(side_effect=OSError("synthetic close-record failure"))
        await runner._close_position(positions[0])
        assert len(exchanges["arcus"].requests) == 2
        manager.record_close = record_close
        assert await manager.get_open_positions() == []
        assert all(exchange.position_qty == 0 for exchange in exchanges.values())
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_funding_daemon_holds_business_lock_across_ticks(tmp_path):
    import asyncio

    store = PersistenceStore(tmp_path / "runner.db", tmp_path / "audit")
    await store.initialize()
    entered = asyncio.Event()
    blocked = asyncio.Event()

    async def scan(**kwargs):
        entered.set()
        await blocked.wait()
        return []

    monitor = SimpleNamespace(scan_once=scan)
    first = AutoArbRunner(monitor, HedgedPositionManager(store), AsyncMock(), ArbConfig(dry_run=True))
    second = AutoArbRunner(monitor, HedgedPositionManager(store), AsyncMock(), ArbConfig(dry_run=True))
    task = asyncio.create_task(first.run())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        with pytest.raises(RuntimeError, match="already running"):
            await second.run()
    finally:
        task.cancel()
        await task
        await store.close()
